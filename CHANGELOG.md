# Changelog

What was actually delivered, by date. Intent and scope live in [specs/](specs/).

## 2026-12-14 — OpenAI-compatible teacher connection (spec 006)

- New crawl connection `openai` for llama.cpp, vLLM or LM Studio servers. The address goes in `data/config.json` → `openai.base_url`, and an optional key in `CKE_OPENAI_API_KEY`. Reasoning is on and output is not capped. Stop cancels within about 0.5 s.
- The crawl moved from `opencode-go/deepseek-v4.1-flash` (monthly limit reached) to a local `qwen4-35b-a3b`. On stored prompts its review caught all three known-wrong worked examples. The MacBook's 3–4B models passed all of them.
- Tests: 150 pass.

## 2026-12-13 — Basic Reasoning domain (spec 005)

- Eighth starting domain `basic-reasoning` with twelve seeded topics: counting and tracking, ordering and queues, breaking a problem into steps, asking for missing information, answering with a question, finding mistakes, comparing and grouping, if-then and true or false, directions and position, time and dates, estimating and sense checks, writing down what you know.
- The domain is one level deep (`DOMAIN_DEPTH`), and its extraction prompt allows abstract worked examples (people A/B/C, objects, numbers, directions, dates).
- A continuation session may add starting domains and keeps the pending work of the old ones.
- Tests: 144 pass.

## 2026-12-12 — Benchmark retries (spec 004)

- `cke.bench` retries network failures with backoff (5 s doubling to 60 s) for up to `--retry-for` seconds (default 30 min) before recording an error.

## 2026-12-11 — Markdown library mirror (spec 003)

- Every active procedure is written to `library/<domain>/<id8>-<slug>.md`, with a README index per domain (grouped by topic) and for the whole library. Output is deterministic; stale files are removed.
- The server re-exports within 30 s of a library change. `data/config.json` → `library.git_interval_s` commits only `library/` at most once per interval, and `library.push` pushes it.
- New command `python3 -m cke export-md` rebuilds the mirror from SQLite.
- Tests: 133 pass, including commit and push against a temporary repository.

## 2026-12-10 — Standalone repository (v0.13.0, spec 002)

- Extracted the CKE extractor/distiller from Archimedev into the `cke` package, started with `python3 -m cke serve`. No third-party dependencies.
- New CKE-only host: SQLite storage that applies the CKE schema idempotently, an HTTP server, a minimal config (default model per CLI) and a CLI with `--host` (default `127.0.0.1`), `--port`, `--data-dir` and `--db`.
- An existing Archimedev `conversations.sqlite3` opens with `--db`. Procedure documents and crawler tables keep their shape.
- Removed: conversations and runs, lessons, recipes, agents, benchmarks, paired-trial experiments, task sets, the pilot install route and the dashboard route.
- Response header `X-CKE-Version` replaces `X-Archimedev-Version`. Sandbox hints point to `python3 -m cke serve`.
- Tests: 121 pass with a scripted teacher, a scripted Ollama server and fake CLIs. The pilot procedures remain only as the fixture `tests/seed_library.py`.
- Specifications follow the CDD structure in `specs/`. Recorded live crawl moved to `specs/001-crawl-smoke-result.json`.

## 2026-11-28 — CKE-only application in Archimedev (v0.12.8)

- Archimedev reduced its UI to CKE. Conversations and Library navigation left the page; the backend still carried the chat stack.

## 2026-11-26 — Recursive model-driven crawler in Archimedev (v0.12.0–v0.12.7, spec 001)

- Two-stage teacher loop: the model reviews the library, selects a competence gap, extracts procedures and proposes child topics. Later iterations see the updated library.
- Paginated catalogue review and budgeted procedure context, with recorded scope and full model inputs and outputs. Scoped saturation, depth and resource limits have distinct stop reasons.
- Transactional procedure and frontier checkpoints, exact deduplication, restart recovery and a persisted selected gap.
- Fixed seven starting domains. Configuration, Session, Log, Knowledge map and Coverage tabs. Persisted configuration and per-backend model preferences. Reversible session deletion.
- One bounded format-correction request for malformed JSON, missing collections or a missing stop flag.
- Automatic consecutive sessions: Pause, Stop and Resume survive restarts; pending topics, ancestry and the selected gap roll over; failed workers retry with backoff from 10 s to 5 min.
- Global progress: unique topics, explored, covered, unexplored and saved procedures across all sessions.
- Global topic identity: each proposed child is compared with every catalogue page; equivalent topics are reused with aliases; uncertain matches never publish.
- Plain English, concrete steps and a mandatory worked example for every new procedure; an everyday example for every selected gap.
- Verified with scripted-teacher tests, Chromium desktop and mobile QA, and a four-request live Claude Opus crawl that saved two procedures and explored a discovered subtopic.

## 2026-11-26 — Controlled pilot in Archimedev (v0.11.0)

- Immutable English procedure revisions, an open domain hierarchy, provenance and evidence records.
- Three hand-authored candidate procedures and 54 synthetic screening tasks with deterministic reference answers.
- Paired recipe experiments with frozen budgets, randomized order and seeds, cancellation and durable SSE replay. Superseded by the crawler and not part of this repository.
