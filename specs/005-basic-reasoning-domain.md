# 005 — Basic Reasoning domain

## 1. TL;DR

Add an eighth starting domain, Basic Reasoning, with twelve seeded topics for elementary reasoning moves: counting, ordering, splitting into steps, asking, checking. The domain stays one level deep, and its worked examples may be abstract puzzles.

## 2. Abstract

**Current state.** The crawl starts from seven fixed domains and grows the topic tree itself (spec 001). On 2026-12-13 the library holds 338 procedures, 48–49 per domain.

**Gap or problem.** The extraction prompt asks for everyday situations, and each child topic must narrow its parent. The library therefore drifts towards narrow office and household practice. It has few elementary, general reasoning moves. The first benchmark run (spec 004) shows no gain from the library on BIG-Bench Hard reasoning tasks.

**Rationale for the change.** Elementary moves (keep a tally, track a state after each swap, check each step, follow left and right after turns) transfer across tasks and are what a small model lacks. Seeding the topics stops the crawler from drifting into niches. A depth limit keeps the domain basic. Abstract examples make procedures apply to short text puzzles.

**Decision history.** 2026-12-13: after reviewing the 338 procedures and the generation prompts, the operator asked for a "turbo basic" reasoning category: counting on fingers, queues, asking for missing information, finding mistakes, answering with a question, splitting a problem into steps. The operator accepted the proposed list of twelve topics.

## 3. Objective

**Goals**
- Starting domain `basic-reasoning` ("Basic Reasoning").
- Twelve seeded topics queued under it whenever a session starts the domain.
- Topic depth for this domain limited to 1, whatever `max_depth` is.
- Extraction prompt for this domain: elementary, general procedures; abstract worked examples allowed.
- A continuation session may add a domain without dropping the pending work of the old ones.

**Out of scope**
- Benchmark-specific procedures. The prompt does not mention any benchmark.
- Per-domain settings in the UI.
- Reorganising the existing seven domains.

**Success criteria**
- A new session has eight roots and the twelve Basic Reasoning topics.
- No Basic Reasoning topic deeper than 1 is queued or proposed.
- Domain balancing gives the empty domain catch-up turns until it reaches the others.

## 4. Artefact Inventory

**System**

| Artefact | State |
|---|---|
| `cke/schema.py`: `DOMAINS`, `DOMAIN_DEPTH`, `ELEMENTARY_DOMAINS`, `SEED_TOPICS` | to change |
| `cke/crawler.py`: `depth_limit()`, elementary instruction in `extract_prompt` | to change |
| `cke/crawl_store.py`: seeding, per-root depth, continuation that adds domains | to change |
| `cke/http.py`: error text no longer says "seven" | to change |
| `tests/` | to change |

**Data**

| Artefact | State |
|---|---|
| `cke_domains`: root `basic-reasoning` and twelve topics; `topic_meta:<id>` focus for each | to create (on start) |
| Saved crawl configuration: domain list | to change (save the configuration again) |

## 5. Functional Domain Changes

**State**
- Seeded topic ids are `topic_id(name, "basic-reasoning")`, the same ids the topic review gives a proposal of that name under that root. A proposal of the same name is reused, not duplicated.

**Rules**
- `depth_limit(config, root) = min(max_depth, DOMAIN_DEPTH.get(root, max_depth))`. It applies to queuing, to the child topics accepted from an extraction and to the `depth_limit` shown to the model.
- Seeds are queued only when the root's depth limit is at least 1. A seed explored in an earlier session starts as done or covered, like any reused topic.
- Continuation keeps the frontier when `max_depth` is unchanged and the new domain list contains the old one; new roots and their seeds are added.

**Resilience**
- Seeding uses `INSERT OR IGNORE`, so a restart or a second session never duplicates a topic.

**Data**
- Existing procedures, topics and sessions are unchanged.

## 6. Critical Path

**Goal.** Basic Reasoning procedures are produced and saved.

**Minimum scope.** Schema root → seeded frontier → plan → extract with the elementary instruction → review → checkpoint.

**Order of evidence.**
1. Unit tests: seeded session, depth limit, prompt, continuation adding a domain.
2. Live crawl: the first Basic Reasoning procedures appear in `library/basic-reasoning/`.

**Completion condition.** At least one Basic Reasoning procedure is saved by the live crawl.

## 7. Control Gates

| Gate | Pass condition | Verification | Blocks | Negative gate |
|---|---|---|---|---|
| Unit | All tests pass | `bash scripts/ci.sh` | Live | No topic deeper than 1 under `basic-reasoning` |
| Live | A saved procedure under `basic-reasoning` | `library/basic-reasoning/README.md` | — | — |

## 8. Expected Outcome

**Direct effect.** A domain of elementary, general reasoning procedures.

**Measurable effect.** Catch-up balancing should fill the domain to about the size of the others (about 48 procedures). A later benchmark run (spec 004) can use these procedures.

**Side effects.** The other domains get fewer turns until the new one catches up.

**Rollback.** Remove the domain from `DOMAINS` and save the configuration again. Saved procedures stay in the library.

## 9. Additional Information

**Rejected alternatives**
- Letting the crawler discover the topics from the root: it drifts into narrow topics, as the other domains show.
- Changing the everyday-example rule for all domains: the other domains are meant for everyday practice.

**Technical debt**
- A topic placed by review under a Basic Reasoning topic from another domain is stored but never queued (the depth limit blocks it).

**External dependencies**
- None.

**Sources and questions**
- Open: whether abstract examples make procedures too close to puzzle answers.
