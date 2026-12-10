# 002 — Standalone CKE repository

## 1. TL;DR

Move the CKE extractor/distiller out of the Archimedev application into this public repository as the `cke` package. Only the code that distills knowledge comes along. Conversations, agents, benchmarks and experiments stay behind.

## 2. Abstract

**Current state.** Before this change, CKE lived inside Archimedev (`archimedev/cke/`). It depended on the host's conversation storage, chat loop, execution service and run ledger. The shared SQLite file (`conversations.sqlite3`, schema 15) also held conversations, runs, lessons, recipes and agent runs.

**Gap or problem.** The crawler could not be developed, tested or published on its own. Its runtime pulled in about 2,500 lines of chat code (storage, loop, execution, ledger, knowledge matching) it never used for distillation.

**Rationale for the change.** The crawler only needs a SQLite connection with a transaction boundary, a clock, the model adapters and an HTTP host. A small CKE-only host makes the engine self-contained and keeps the existing data readable.

**Decision history.** In Archimedev, commit "Keep only CKE in the Archimedev application" (2026-11-28) already reduced the UI to CKE, but the backend still carried the chat stack. On 2026-12-10 the crawler was extracted here as v0.13.0. Experiments, pilot tasks and conversation-based procedure selection were left out, because they evaluate or consume knowledge rather than distill it.

## 3. Objective

**Goals**
- A self-contained `cke` package, started with `python3 -m cke serve`, with no third-party dependencies.
- Unchanged crawler behaviour as defined in spec 001.
- The schema stays compatible: an existing Archimedev database opens with `--db`.
- A test suite that never calls a real model.

**Out of scope**
- Conversations, runs, lessons, recipes, planning partner, agents, reflection workflows, benchmarks (HumanEval+/MBPP) and Langflow experiments.
- Paired-trial experiments, task sets and the pilot install route.
- Migrating data out of an existing Archimedev database.

**Success criteria**
- Every crawler, library, scheduling, topic identity, procedure review and adapter test from Archimedev passes, except tests that only exercised removed parts.
- `GET /`, `/api/info` and every `/api/cke/*` route used by the page answer `200` on an empty database.
- The removed routes (`pilot`, `experiments`, `task-sets`, `dashboard`) answer `404`.

## 4. Artefact Inventory

**System**

| Artefact | State |
|---|---|
| `cke/` crawler modules copied from `archimedev/cke/` with imports rewritten | to create |
| `cke/storage.py`: SQLite host (transaction, query, clock); CKE schema applied idempotently on open | to create |
| `cke/server.py`: page, `/api/info`, `/api/changes`, `/api/cke/*` | to create |
| `cke/config.py`: only the per-CLI default models | to create |
| `cke/__main__.py`: `serve` with `--host` (default `127.0.0.1`), `--port`, `--data-dir`, `--db` | to create |
| `cke/http.py`: pilot, task-set, experiment and dashboard routes | to change |
| `cke/integration.py`: only the teacher adapter | to change |
| `cke/repository_sqlite.py`, `cke/models.py`: task-set, experiment and conversation-selection code | to change |
| `cke/experiments.py`, `cke/pilot.py`, `cke/selection.py` | to remove |
| `scripts/ci.sh`: compile, check inline JS, run unit tests | to create |

**Data**

| Artefact | State |
|---|---|
| `data/cke.sqlite3` (default store) | to create |
| `cke_task_sets`, `cke_experiments`, `cke_trials`, `cke_events` in the new schema | to remove |
| Existing `conversations.sqlite3` on the Archimedev host | exists |

**Organization**

| Artefact | State |
|---|---|
| Public GitHub repository `michalasobczak/archimedev-cke` | exists |
| License | [TO BE DETERMINED] |

## 5. Functional Domain Changes

**State**
- No new states. Crawl, session and topic states stay as in spec 001.

**Rules**
- The default store is `<data-dir>/cke.sqlite3`. `--db FILE` selects any SQLite file, including an Archimedev database with `cke_*` tables.
- On open, the CKE tables are created with `CREATE TABLE IF NOT EXISTS`. Tables of other applications are never touched.
- The server binds to `127.0.0.1` by default. A non-loopback host prints a no-authentication warning.
- The change feed carries only `cke_session`, `cke_procedures_saved`, `reset` and `shutdown`.
- The response header `X-CKE-Version` replaces `X-Archimedev-Version`. The page checks it against `PAGE_VERSION`.

**Resilience**
- One process per data directory (`cke.lock`). A busy port or a locked directory exits with a clear message before touching data.
- Crawler recovery on startup is unchanged: active sessions are marked `interrupted`.

**Data**
- Procedure documents, revisions and crawler tables keep their exact shape, so libraries exported from Archimedev import unchanged.
- The hand-authored pilot procedures survive only as the test fixture `tests/seed_library.py`.

## 6. Critical Path

**Goal.** The extracted package runs the same crawl as Archimedev did.

**Minimum scope.** Package import → storage open → controller recovery → crawl with a scripted teacher → library and tree routes.

**Order of evidence.**
1. The Archimedev CKE suite as a baseline: 138 tests pass on the source checkout.
2. The ported suite on the `cke` package.
3. An in-process smoke run of every route the page uses.

**Completion condition.** All gates in section 7 pass and the code is pushed to `main`.

## 7. Control Gates

| Gate | Pass condition | Verification | Blocks | Negative gate |
|---|---|---|---|---|
| Unit | Ported suite passes (121 tests) | `bash scripts/ci.sh test` | Integration | No test imports a removed module (`loop`, `storage` chat API, `experiments`, `pilot`) |
| Integration | Real subprocess CLI crawl passes | `CliIntegrationTest` | Contract | Only fake CLIs are reachable |
| Contract | Page and `/api/cke/*` routes answer `200` on an empty store; removed routes answer `404` | `LibraryRoutesTest.test_removed_experiment_routes_are_unknown`, in-process smoke run | Manual | Removed routes never reach a handler |
| Build | Python compiles; the page's inline JavaScript passes `node --check` | `bash scripts/ci.sh build` | Manual | — |
| Manual | `python3 -m cke serve` against a copy of the Archimedev database shows the existing knowledge map | Operator check | — | The original database file is not modified by the check |

## 8. Expected Outcome

**Direct effect.** CKE is a separate, public, dependency-free project of about 4,600 lines of Python instead of about 10,300.

**Measurable effect.** Package size and test runtime: 121 tests in about 10 s.

**Side effects.** Paired-trial evaluation of procedures is no longer available in this codebase. The UI keeps the Archimedev brand mark.

**Rollback.** Archimedev remains unchanged and keeps serving CKE from its own repository.

## 9. Additional Information

**Rejected alternatives**
- Copying the whole Archimedev backend: it keeps the chat stack and the schema-15 migration chain the crawler does not use.
- Keeping the `archimedev` package name: rejected for a clean `cke` namespace. Environment variables for model CLI tokens keep their `ARCHIMEDEV_` names for compatibility.
- Keeping the UI screenshots: they showed the removed Library and Conversations navigation.

**Technical debt**
- `cke/backends.py` still contains executor-oriented code (retry budgets, loop detection) shared with the old chat executor. The teacher only uses the CLI adapter and the strict Ollama path.
- The manual gate (opening a copy of the Archimedev database) has not been run yet.

**External dependencies**
- Python 3.9+, and Node.js for the optional JavaScript check.

**Sources and questions**
- Source: Archimedev at commit `33573d3`, modules `archimedev/cke/*`, `backends.py`, `server.py`, `storage.py`, `config.py`, `__main__.py`.
- Open: choose a license for the public repository.
