> Design spec carried over from Archimedev, where CKE lived next to a chat application. This repository
> contains only the recursive crawler and its procedure library: the Library/Conversations navigation,
> conversation runs and the paired-trial experiments mentioned below are not part of it.

# Cognitive Knowledge Engine recursive crawler

Status: current scope implemented in v0.12.0, 2026-11-26. The requested first workflow is recursive knowledge extraction from a model, with a simple interface. Experimental evaluation and automated production promotion are deferred.

## User workflow

The main navigation has three sections: **CKE**, **Library** and **Conversations**. Chat-specific supervisor/executor controls belong inside Conversations. Library includes saved cognitive procedures alongside the existing lessons and technical recipes.

CKE has one form with the source connection, model and starting domains. Connections reuse existing Codex, Claude, OpenCode and Ollama adapters. Configured CLI model defaults are visible and resolved into the saved session configuration. The seven initial domains are fixed on both the interface and session creation API. The user can start immediately; there is no pilot-library installation step.

Optional limits cover recursion depth, model calls, active elapsed time and prompt sizing. The source model performs both research planning and procedure extraction. Each is a separate model request, counted against the same session limit.

## Discovery process

1. Build a compact index of the existing library and a view of pending topics.
2. Ask the source model which missing competence is worth investigating. Its structured decision includes a pending topic ID, the proposed gap and its reasoning.
3. Persist that decision before extraction. The application validates the topic ID against the frontier that the model actually saw.
4. Supply the chosen gap, its topic path and related existing procedures to the same model. Ask for self-contained English cognitive procedures and narrower child topics.
5. Validate the entire response. Atomically save procedures, skip exact duplicates, complete the topic and enqueue valid new children.
6. Return to planning with the updated library. Each round sets a catch-up target equal to the largest active procedure count among eligible domains. The least populated domains get additional turns until they reach that target or a turn yields no saved procedure. Each eligible domain then gets one regular turn. The phase, target and turns survive session rollover. Within the selected domain the model chooses a gap from the least recently explored available sibling branches. A domain with an empty queue can return with feedback from earlier attempts. A scoped stop marks the reviewed topics as covered.

The frontier begins with the fixed seven domains. All subsequent topics come from model responses. A topic cannot exceed the configured depth, and repeated topic names within a session are not re-enqueued. Root depth is zero.

Gap judgments and semantic novelty are model hypotheses. Exact duplicate detection normalizes executable content, including applicability, exceptions, verification and limitations. Different conditions must not be erased by merging. This milestone does not claim semantic equivalence detection or validated improvement in a small executor.

## Context management

Planning receives the starting domain map, a bounded set of pending topics, and compact procedure entries containing identity, name, purpose and applicability. Long fields are shortened in this index; the original procedure remains intact in storage.

The index is paginated under a conservative byte budget. Each planning operation records which procedure IDs and topics were included, the offset, total counts and catalogue hash. If the catalogue changes between pages, review starts again at the first page. Candidate topic groups are also bounded, with unreviewed counts preserved.

Extraction receives whole related procedures, ordered by lexical overlap with the topic. Procedures that do not fit are omitted as whole records, and the number omitted is recorded. The model is explicitly told that novelty beyond the supplied knowledge is unconfirmed. This retrieval is an initial implementation, with semantic selection left for later measured improvement.

Both input builders check the final serialized prompt before dispatch. Ollama receives configured context and output limits through the existing strict adapter. CLI connections receive bounded prompts, but their actual provider-side context window, output usage and monetary cost are not controlled by these fields. The UI labels them as a context budget and output reserve.

## End conditions

The process can finish because:

- All discovered topics are processed through the configured depth or become leaves.
- The model reports no useful additional gaps in every reviewed pending scope.
- The model-call limit is reached.
- The active elapsed-time limit is reached.
- The user presses Stop.
- A model, parse or storage error requires attention.

A model stop judgment on a partial catalogue page advances to the next page. Only after the complete index has been reviewed for the visible topic group are those topics marked covered. Other pending groups still require review. Model-assessed saturation is recorded as scoped, and never described as proof of a complete knowledge base. The session exposes its actual stop reason separately from its state.

## Persistent state and control

SQLite migration 10 adds:

| Table | Purpose |
|---|---|
| `cke_sessions` | Frozen configuration, state, counters, elapsed time, selected gap and index cursor. |
| `cke_frontier` | Starting/discovered topics, parentage, depth and queued/done/covered state. |
| `cke_crawl_operations` | Planning/extraction inputs, raw responses, scope, results, errors and duration. |
| `cke_session_events` | Ordered durable events for snapshot/replay and reconnect. |

Procedures and domains reuse the existing versioned CKE library. A small public transaction boundary allows library writes to participate in the same transaction as frontier and operation checkpoints. Existing conversations, lessons, recipes and older CKE records are preserved.

Session states are `queued`, `running`, `pausing`, `paused`, `completed`, `budget_exhausted`, `stopping`, `stopped`, `interrupted` and `failed`. One crawler worker runs at a time. Pause and Stop cancel the active CLI process or Ollama request using existing adapter cancellation.

Paused, failed or interrupted sessions can resume with the same frozen configuration while budget remains. A saved planning decision survives a pause or restart, so extraction resumes that gap. Cancelled calls still consume the reserved call count. Stopped sessions remain stopped. A restart marks in-flight responses uncertain. Automatic mode continues from its checkpoint when enabled and preserves scheduled retry deadlines across restarts.

The browser can disconnect or navigate elsewhere without stopping the worker. Its URL can identify a session, and SSE supports `Last-Event-ID`. Full prompts and responses are available on demand, while the normal session snapshot contains compact operation summaries.

## Module boundaries

- `cke/crawler.py`: configuration validation, prompt building, structured response parsing and worker state machine.
- `cke/crawl_store.py`: durable frontier, context views, transactional checkpoints and library integration.
- `cke/integration.py`: source-model adapters using existing CLI/Ollama implementations.
- `cke/http.py`: session/library HTTP routes and progress streaming.
- `storage.py`: existing migration registry and shared SQLite transaction/query interface.
- `static/index.html`: the three main sections and one crawler screen, using existing safe DOM rendering, themes and responsive behavior.

No application dependency or parallel model invocation framework is added. The prior experimental engine is not part of the current interface or crawler loop.

## HTTP contract

`POST /api/cke/sessions` accepts backend, model and limits; it always uses the fixed seven domains; it returns `202` with the session ID and resource URL. Invalid configurations return `400`, active-session or invalid-transition conflicts return `409`, and unknown resources return `404`.

`GET /api/cke/sessions` lists recent sessions. `GET /api/cke/sessions/{id}` returns configuration, frontier, counters, selected gap, operations and stop reason. `POST` to `/pause`, `/resume` or `/stop` controls the selected session. `GET /events?after=N` streams durable progress. `GET /operations/{operation_id}` returns full model input/output for an operation.

`GET /api/cke/config` provides connections and configured model defaults. Existing `/api/cke/recipes` and versioned library endpoints provide stored procedures. UI routes are `#/cke`, `#/cke/sessions/{id}`, `#/library/cognitive` and `#/conversations`; existing conversation and task URLs remain valid.

## Verification

Deterministic coverage includes model-selected rather than FIFO topics, recursive children, updated knowledge in subsequent planning calls, scoped saturation, catalogue/topic pagination, catalogue changes, whole-record context admission, pause/resume between phases, cancellation, call/time limits, explicit recovery, atomic rejection of malformed recipes, exact duplicates and configured model defaults. A CLI integration case uses actual subprocesses with a scripted model.

Chromium QA covers model selection, extracted/discovered content, reload, pause/resume, Stop, Library and Conversations transitions, active main navigation, mobile width and dark theme.

A live check with the configured Claude Opus completed four real requests: planning and extraction for Formal and Informal Logic, followed by planning and extraction for the discovered child topic Selecting charitable unstated premises. It saved two procedures and ended at the configured depth. The separate test database did not modify application data. The recorded result is `docs/cke/crawl-smoke-result.json`; it verifies the mechanics of recursion and distillation, not downstream recipe effectiveness.

Verification on 2026-11-26: compilation and JavaScript syntax checks passed; the full suite ran 438 cases (436 passed, two skipped). Chromium QA passed the current crawler and main navigation on desktop and mobile/dark. The existing application process was observed still serving v0.10.0; loading the new backend requires the Agentaro-managed restart specified in `agentaro.yml`.

## Interface and operational updates in v0.12.3

The crawler has Configuration, Session, Log and Knowledge map tabs. The Knowledge map expands each domain/subdomain with descendant counts and individual procedure content, loaded on expansion. Log entries have timestamps and chronological event order.

Connection/model/limits persist in `cke_settings`, with automatic saving, an explicit Save configuration button and remembered models per backend. Removing a session is a reversible history archive; procedures and operation evidence remain. Active sessions must be stopped or paused before removal.

One automatic format-correction request handles malformed JSON and missing top-level collections, without resetting the configured request budget. The original response and correction are recorded. If the worker then fails, the automatic scheduler logs the error and retries the checkpoint with exponential backoff (10 seconds to five minutes). A completed model request resets the backoff. Manual mode exposes Resume.

The user explicitly authorized standalone server management. `scripts/restart-server.sh` now detaches a separate process session, and the deployed backend reports v0.12.3 on port 8765. The UI displays load errors and disables Start when its backend is unavailable, instead of leaving Sessions at Loading.

Final verification for v0.12.3: 446 test cases ran successfully (444 passed, two skipped); Chromium covered persisted model settings, aligned controls, fixed domains, crawl tabs, dated logs, tree expansion, procedure contents and reversible session deletion. The standalone server was verified running on port 8765 with working configuration GET/POST and the knowledge-tree endpoint.
