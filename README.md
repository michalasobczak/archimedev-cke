# archimedev-cke — Cognitive Knowledge Engine

CKE extracts cognitive procedures from a language model and distills them into a versioned library. It covers eight fixed starting domains:

1. Cognitive Science
2. Decision Theory
3. Epistemology
4. Formal and Informal Logic
5. Heuristics
6. Metacognition
7. Problem-Solving Methodology
8. Basic Reasoning (elementary moves such as counting, ordering and checking; twelve seeded topics, one level deep)

This repository has only the extractor/distiller, taken from Archimedev. It does not include the chat application, conversation runs, lessons, agents, benchmarks or paired-trial experiments.

## How it works

One teacher model does both the planning and the extraction. The crawl repeats these steps:

1. **Plan.** Read the domain map and a compact, paginated index of the procedures already saved. Ask the model which pending topic has the most important missing competence, and why.
2. **Extract.** Give the model the chosen gap, its topic path and the related procedures that fit the prompt budget. Ask for new English procedures with purpose, applicability, steps, verification, limitations and a worked example, plus narrower child topics.
3. **Review.** Validate the response, skip exact duplicates and review each procedure against the existing ones (save, revise, merge or reject).
4. **Place topics.** Compare each proposed child topic with every page of the global topic catalogue. The model then decides whether it reuses an existing topic or becomes a new node under a justified parent.
5. **Checkpoint.** Save procedures, frontier, operations and events in one SQLite transaction. The next planning call sees the updated library.

Domain balancing gives smaller domains catch-up turns. Within a domain, the least recently explored sibling branches get priority. A crawl stops when the model reports no further gap in every reviewed scope, or when a depth, request or time limit is reached, or when you press Stop. That stop is a model judgment, not proof that the library is complete. You can pause or stop a session, resume it after a server restart, and inspect every model input and output.

The extracted procedures are browsable as Markdown in [library/](library/README.md), generated from SQLite and committed hourly.

## Critical path

Teacher adapter → plan → persisted gap → extract → review → checkpoint → the next plan sees the new procedure and child topic. Evidence, in order: scripted-teacher unit tests, a real-subprocess CLI test, and a bounded live crawl with Claude Opus ([specs/001-crawl-smoke-result.json](specs/001-crawl-smoke-result.json)) that saved two procedures and explored a discovered child topic.

## Specifications

Each change is specified in [specs/](specs/) using the fixed CDD structure. What was actually delivered is in [CHANGELOG.md](CHANGELOG.md), and the tests are the proof.

| Spec | Title | Status |
|---|---|---|
| [001](specs/001-recursive-knowledge-crawler.md) | Recursive knowledge crawler | Delivered (Archimedev v0.12.0–v0.12.8, 2026-11-26/28) |
| [002](specs/002-standalone-cke-repository.md) | Standalone CKE repository | Delivered (v0.13.0, 2026-12-10); manual gate pending |
| [003](specs/003-markdown-library-mirror.md) | Markdown library mirror | Delivered (2026-12-11); manual gate pending |
| [004](specs/004-paired-reasoning-benchmark.md) | Paired reasoning benchmark (4B model with and without CKE) | In progress (2026-12-11) |
| [005](specs/005-basic-reasoning-domain.md) | Basic Reasoning domain | Delivered (2026-12-13) |
| [006](specs/006-openai-compatible-teacher.md) | OpenAI-compatible teacher connection | Delivered (2026-12-14); live gate pending |
