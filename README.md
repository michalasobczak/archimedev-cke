# archimedev-cke — Cognitive Knowledge Engine

CKE extracts cognitive procedures from a language model and distills them into a versioned library. It covers seven fixed starting domains:

1. Cognitive Science
2. Decision Theory
3. Epistemology
4. Formal and Informal Logic
5. Heuristics
6. Metacognition
7. Problem-Solving Methodology

This repository has only the extractor/distiller, taken from Archimedev. It does not include the chat application, conversation runs, lessons, agents, benchmarks or paired-trial experiments.

## How it works

One teacher model does both the planning and the extraction. The crawl repeats these steps:

1. **Plan.** Read the domain map and a compact, paginated index of the procedures already saved. Ask the model which pending topic has the most important missing competence, and why.
2. **Extract.** Give the model the chosen gap, its topic path and the related procedures that fit the prompt budget. Ask for new English procedures with purpose, applicability, steps, verification, limitations and a worked example, plus narrower child topics.
3. **Review.** Validate the response, skip exact duplicates and review each procedure against the existing ones (save, revise, merge or reject).
4. **Place topics.** Compare each proposed child topic with every page of the global topic catalogue. The model then decides whether it reuses an existing topic or becomes a new node under a justified parent.
5. **Checkpoint.** Save procedures, frontier, operations and events in one SQLite transaction. The next planning call sees the updated library.

Domain balancing gives smaller domains catch-up turns. Within a domain, the least recently explored sibling branches get priority. A crawl stops when the model reports no further gap in every reviewed scope, or when a depth, request or time limit is reached, or when you press Stop. That stop is a model judgment, not proof that the library is complete. You can pause or stop a session, resume it after a server restart, and inspect every model input and output.

## Critical path

Teacher adapter → plan → persisted gap → extract → review → checkpoint → the next plan sees the new procedure and child topic. Evidence, in order: scripted-teacher unit tests, a real-subprocess CLI test, and a bounded live crawl with Claude Opus ([specs/001-crawl-smoke-result.json](specs/001-crawl-smoke-result.json)) that saved two procedures and explored a discovered child topic.

## Specifications

Each change is specified in [specs/](specs/) using the fixed CDD structure. What was actually delivered is in [CHANGELOG.md](CHANGELOG.md), and the tests are the proof.

| Spec | Title | Status |
|---|---|---|
| [001](specs/001-recursive-knowledge-crawler.md) | Recursive knowledge crawler | Delivered (Archimedev v0.12.0–v0.12.8, 2026-11-26/28) |
| [002](specs/002-standalone-cke-repository.md) | Standalone CKE repository | Delivered (v0.13.0, 2026-12-10); manual gate pending |

## Requirements

- Python 3.9+ with the standard library only (no dependencies).
- At least one signed-in model connection: the `claude`, `codex` or `opencode` CLI, or a local [Ollama](https://ollama.com) model.

## Run

```bash
python3 -m cke serve
```

Then open http://127.0.0.1:8765/. The page has the **Configuration**, **Session**, **Log**, **Knowledge map** and **Coverage** tabs. Crawling starts as soon as the server starts. A new database uses the `claude` connection if `config.json` names a Claude model, and `codex` otherwise. To use another connection, press Pause, choose the connection and model, save the configuration and press Resume. Pause, Stop and Resume are remembered across restarts.

Options:

- `--host` (default `127.0.0.1`). The server has no authentication, so do not expose it on untrusted networks.
- `--port` (default `8765`).
- `--data-dir` (default `CKE_DATA_DIR` or `data/`). It holds `config.json`, `cke.sqlite3` and a lock file.
- `--db FILE`: use another SQLite file. An existing Archimedev `conversations.sqlite3` with `cke_*` tables opens directly.

Optional `data/config.json` with default models per CLI:

```json
{"supervisor": {"models": {"claude": "opus", "codex": "gpt-5"}}}
```

Audit stored topic placement with the saved model, using a read-only snapshot:

```bash
python3 -m cke.audit_topics --max-requests 20 [--topic ID] [--db FILE]
```

## HTTP API

| Route | Purpose |
|---|---|
| `GET/POST /api/cke/config` | Connections, saved configuration, model preferences, fixed domains |
| `GET/POST /api/cke/autorun` | Scheduling state; `{action: "pause" \| "resume" \| "stop"}` |
| `GET /api/cke/sessions`, `GET /api/cke/sessions/{id}` | Sessions, frontier, selected gap, operations |
| `POST /api/cke/sessions/{id}/pause\|resume\|stop\|archive` | Session control |
| `GET /api/cke/sessions/{id}/events?after=N` | Durable SSE progress (supports `Last-Event-ID`) |
| `GET /api/cke/sessions/{id}/operations/{op}` | Full model input and response of one call |
| `GET /api/cke/sessions/{id}/topics/{topic}` | History of one topic across sessions |
| `GET /api/cke/tree`, `GET /api/cke/coverage`, `GET /api/cke/domains` | Knowledge map and coverage history |
| `GET /api/cke/recipes`, `GET /api/cke/recipes/{id}[/versions]` | Saved procedures and their revisions |
| `GET /api/cke/library/export`, `POST /api/cke/library/import` | Library JSON (import supports `dry_run`) |
| `GET /api/changes` | Server-wide change feed (SSE) |

## Layout

| Module | Role |
|---|---|
| `cke/crawler.py` | Configuration, prompt building, response parsing, crawl state machine |
| `cke/crawl_store.py` | Durable frontier, context views, transactional checkpoints |
| `cke/topics.py`, `cke/procedure_review.py` | Topic identity/placement review and procedure review |
| `cke/balance.py` | Domain catch-up scheduling |
| `cke/autorun.py` | Automatic session scheduling, retries with backoff |
| `cke/repository_sqlite.py`, `cke/models.py`, `cke/schema.py` | Versioned procedure library, validation, schema |
| `cke/cases.py` | Per-topic history across sessions |
| `cke/integration.py`, `cke/backends.py` | Teacher model adapters (Claude/Codex/OpenCode CLI, Ollama) |
| `cke/http.py`, `cke/server.py`, `cke/static/index.html` | HTTP routes, server, single-page UI |
| `cke/storage.py`, `cke/config.py`, `cke/__main__.py` | SQLite host, settings, CLI |

## Tests

```bash
bash scripts/ci.sh
```

The tests use a scripted teacher, a scripted Ollama server and fake CLIs, so they never call a real model.
