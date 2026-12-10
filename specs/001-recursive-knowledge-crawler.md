# 001 — Recursive knowledge crawler

## 1. TL;DR

One teacher model repeatedly chooses a missing cognitive competence, extracts self-contained English procedures for it and proposes narrower topics. Every result is checkpointed in a versioned SQLite library. The crawl starts from seven fixed domains and grows the topic tree itself.

## 2. Abstract

**Current state.** Before this change, CKE was a controlled pilot. It had three hand-authored procedures, 54 synthetic screening tasks and paired experiments that measured whether recipes help a small executor. Nothing discovered new knowledge.

**Gap or problem.** A hand-authored library does not scale, and the pilot could not say what knowledge is missing. The model that knows the domains was never asked to map them.

**Rationale for the change.** A strong model can act as a teacher. It can review a compact index of what is already known, name a concrete gap, and write procedures with applicability, exceptions, verification and an example. When this runs as a loop and each step sees the updated library, the knowledge base grows from seven roots without manual curation.

**Decision history.** Delivered in Archimedev between v0.12.0 and v0.12.8 (2026-11-26 to 2026-11-28). In order: the two-stage teacher loop, crawler usability and format repair, automatic consecutive sessions, global progress, global topic identity, then examples at the planning stage. The pilot and experiment interface was removed from the crawl loop. Since spec 002 this repository holds the crawler on its own.

## 3. Objective

**Goals**
- Discover and extract cognitive procedures recursively, with no step-creation by the user: the server schedules sessions itself.
- Keep every model decision inspectable: actual input, response, review scope and result per operation.
- Never lose work: transactional checkpoints, resumable sessions, restart recovery.
- Balance growth across the seven domains, and across sibling branches within a domain.
- Avoid duplicate knowledge: exact duplicate procedures are skipped, equivalent topics are reused.

**Out of scope**
- Measuring whether procedures improve a downstream executor. Paired trials existed in the pilot and are not part of this spec.
- Semantic equivalence of procedures beyond model review, and any claim that the library is complete.
- Authentication or multi-user access.
- Parallel model calls: one crawl worker runs at a time.

**Success criteria**
- A crawl started with defaults runs unattended, survives Pause, Stop, Resume and a server restart, and does not re-extract a selected gap.
- Each saved procedure has purpose, applicability (when/unless), steps, verification, limitations and a worked example (situation, application, result).
- Each new topic has a justified parent within the configured depth or waits for classification.
- All behaviour in section 7 is covered by deterministic tests with a scripted teacher.

## 4. Artefact Inventory

**System**

| Artefact | State |
|---|---|
| `cke/crawler.py`: configuration, prompts, response parsing, worker state machine | exists |
| `cke/crawl_store.py`: frontier, context views, checkpoints | exists |
| `cke/topics.py`: topic identity and placement review | exists |
| `cke/procedure_review.py`: review of new procedures against the library | exists |
| `cke/balance.py`: domain catch-up scheduling | exists |
| `cke/autorun.py`: automatic sessions, retry with backoff | exists |
| `cke/cases.py`: per-topic history across sessions | exists |
| `cke/integration.py`, `cke/backends.py`: teacher adapters (Claude, Codex, OpenCode CLI; Ollama) | exists |
| `cke/http.py`, `cke/static/index.html`: routes and single-page UI | exists |
| `cke/audit_topics.py`: read-only placement audit | exists |

**Data**

| Artefact | State |
|---|---|
| `cke_domains`, `cke_recipes`, `cke_recipe_versions`, `cke_validation_records`, `cke_settings` | exists |
| `cke_sessions`, `cke_frontier`, `cke_crawl_operations`, `cke_session_events` | exists |
| [001-crawl-smoke-result.json](001-crawl-smoke-result.json): recorded live crawl | exists |

**Organization**

| Artefact | State |
|---|---|
| Signed-in model CLI or local Ollama model on the host | exists |
| Operator who starts the server outside an agent sandbox | exists |

## 5. Functional Domain Changes

**State**
- Session states: `queued`, `running`, `pausing`, `paused`, `completed`, `budget_exhausted`, `stopping`, `stopped`, `interrupted`, `failed`.
- Frontier topic states: `queued`, `done`, `covered`. Root depth is zero.
- Automatic scheduling mode: `running`, `paused`, `stopped`, with an optional retry deadline. The mode survives reloads and restarts. A new database starts in `running`.
- A session freezes its configuration (backend, model, limits) at creation. Resume never changes it.

**Rules**
1. **Plan.** The model receives the domain map, a bounded set of pending topics and a compact, paginated index of saved procedures (identity, name, purpose, applicability). It returns a pending topic ID, a one-sentence gap, a short reason and an everyday example. The topic ID must belong to the frontier the model actually saw.
2. **Persist the decision** before extraction, so a pause or restart resumes the same gap.
3. **Extract.** The model receives the gap, its topic path and whole related procedures ordered by lexical overlap that fit the prompt budget. Omitted procedures are counted and recorded. It returns procedures and child topics.
4. **Review procedures.** Validate the whole response. Exact duplicates (normalized executable content) are skipped. Different conditions or exceptions are never merged away. Each candidate is reviewed against the catalogue: saved, revised, merged or rejected.
5. **Place topics.** Each proposed child is compared with every page of the global topic catalogue. Equivalent proposals reuse the canonical topic (also across branches and archived sessions) and keep the alternative name as an alias. Broader or narrower topics stay distinct. A new topic needs a justified parent within the configured depth. A first-level category needs two distinct procedure examples. Uncertain or invalid comparisons never publish the topic.
6. **Balance.** Each round sets a catch-up target equal to the largest procedure count among eligible domains. Smaller domains get extra turns until they reach it, or until a turn saves nothing. Then each eligible domain gets one regular turn. Within a domain, less recently explored sibling branches go first.
7. **Stop.** A model "no further gap" on a partial index page moves to the next page. Topics are marked covered only after the full index has been reviewed for that topic group. The session completes only when every pending scope is covered. Depth, request and active-time limits stop the session independently. The stop reason is shown separately from the state.
8. **Roll over.** After a request or time limit, the next session carries pending topics, ancestry, selected gap and balancing phase.
9. **Count requests.** Every planning, extraction, review, comparison, example or format-repair request uses one unit of the same request budget.
10. **Language.** All outputs use plain English and short sentences.

**Resilience**
- One format-correction request for malformed JSON, a missing top-level collection or a missing or textual stop flag. If correction fails, the session fails with an inspectable error and saved procedures stay.
- On worker failure, automatic scheduling retries the checkpoint after 10 s and doubles the delay up to 5 min. A completed model request resets the delay. Pause and Stop cancel a pending retry. The retry deadline survives restarts.
- A server restart marks active sessions `interrupted`. A lost provider response may already have incurred usage.
- If the catalogue changes during paging, the review restarts at page one.
- Pause and Stop cancel the in-flight CLI process or Ollama request.

**Data**
- Procedures are immutable revisions with a content hash. Merges keep historical references addressable.
- Each operation stores its prompt, raw response, review scope, result, duration and error.
- Session events form an ordered journal that SSE replays from `Last-Event-ID`.
- Configuration and per-backend model preferences live in `cke_settings`.

## 6. Critical Path

**Goal.** A procedure extracted by a real model is saved, and the topic it opened is explored in the next step.

**Minimum scope.** Teacher adapter → plan → persisted gap → extract → review → checkpoint → next plan sees the new procedure and child topic.

**Order of evidence.**
1. Scripted-teacher unit tests of plan/extract/checkpoint (`CrawlTest.test_model_discovers_children_and_new_knowledge_changes_next_plan`).
2. Real subprocess CLI with a scripted model (`CliIntegrationTest`).
3. Bounded live crawl with Claude Opus (recorded in `001-crawl-smoke-result.json`).

**Completion condition.** All gates in section 7 pass, and a live crawl saves at least one procedure and explores a discovered child topic.

## 7. Control Gates

| Gate | Pass condition | Verification | Blocks | Negative gate |
|---|---|---|---|---|
| Unit: loop and limits | Children discovered; next plan sees new knowledge; call/time limits and Stop end the worker | `tests/test_crawler.py::CrawlTest` | Integration | Forged or stale topic IDs are rejected; Stop never extracts afterwards |
| Unit: atomicity | A bad recipe rolls back topic expansion and all procedures of the response | `CrawlTest.test_bad_recipe_rolls_back_topic_expansion_and_all_procedures` | Integration | No partial batch is ever visible |
| Unit: topic identity | Synonyms reuse one node; placement needs a valid parent within depth | `tests/test_topic_identity.py` | Integration | Uncertain or invalid identity never publishes a topic |
| Unit: procedure review | Paraphrases and bad examples are not published; merges count once | `tests/test_procedure_review.py` | Integration | Unknown duplicate targets leave the candidate pending |
| Unit: balancing | One turn per domain per round; catch-up closes deficits, then yields | `tests/test_domain_balance.py` | Integration | A stalled catch-up does not move the target |
| Unit: scheduling | Rollover keeps plan and ancestry; backoff survives restart; controls reject stale commands | `tests/test_crawl_autorun.py` | Integration | Pause or Stop prevent new sessions |
| Unit: library | Atomic import, dry run, immutable revisions, versioned routes | `tests/test_cke.py` | Integration | Conflicting revisions never overwrite |
| Integration | CLI adapter drives planning and extraction in real subprocesses | `CliIntegrationTest` | Manual | Only fake CLIs are reachable in tests (`SafetyTest`) |
| Contract | HTTP routes return documented codes (202/400/404/409) and SSE replays from a cursor | `CrawlTest.test_sse_journal_replays_from_cursor_and_ends`, `LibraryRoutesTest` | Manual | Unknown routes return 404 |
| Manual | Live crawl with a real model saves procedures and explores a child | `001-crawl-smoke-result.json` | — | Result does not claim usefulness of the procedures |

## 8. Expected Outcome

**Direct effect.** The library grows without manual curation. Each procedure is traceable to the operation and prompt that produced it.

**Measurable effect.** Knowledge map totals: topics, explored, covered, unexplored, saved procedures. Coverage tab: procedures per domain over time and the share of topics with at least one directly assigned procedure.

**Side effects.** Unattended crawling uses the signed-in CLI account and its quota or credits. Provider-side token and cost usage may be unavailable.

**Rollback.** Pause or Stop scheduling. Sessions can be archived and restored. Procedures are immutable revisions, so a bad revision is superseded, not destroyed. The SQLite file can be replaced from a backup.

## 9. Additional Information

**Rejected alternatives**
- FIFO topic order: replaced by model-selected gaps, so the most valuable gap goes first.
- Appending the whole library to every prompt: replaced by a paginated index and budgeted context.
- Merging near-duplicates automatically: rejected, because it can erase different conditions or exceptions.
- Editable starting domains: removed. The seven domains are fixed.

**Technical debt**
- Related-procedure retrieval is lexical, not semantic.
- CLI connections only receive a conservative prompt budget. Their real context window and output usage are not controlled.

**External dependencies**
- `claude`, `codex` or `opencode` CLI with an existing sign-in, or an Ollama server with an installed model.

**Sources and questions**
- Open: how to measure the practical usefulness of extracted procedures now that paired trials are out of scope.
- Open: when model-assessed saturation is good enough to stop growing a domain.
