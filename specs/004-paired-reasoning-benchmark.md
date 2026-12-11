# 004 — Paired reasoning benchmark: a small model with and without CKE

## 1. TL;DR

Measure whether CKE procedures in the prompt improve a small (about 4B) model on reasoning tasks that are not programming. Every item runs three times: alone, with relevant procedures, and with irrelevant procedures of the same length.

## 2. Abstract

**Current state.** CKE produces a library of procedures (162 on 2026-12-11) but has no evidence that they help any model. Archimedev used paired trials on HumanEval+ and MBPP, which are programming tasks; spec 002 removed them.

**Gap or problem.** The seven CKE domains are about reasoning, judgement and self-checking. A programming benchmark does not test them, and a plain before/after comparison cannot tell useful content from a longer prompt.

**Rationale for the change.** A paired design on public reasoning tasks gives a direct, repeatable answer for a given model and library. A placebo variant separates the effect of relevant content from the effect of extra text.

**Decision history.** 2026-12-11: the operator asked to compare a 4B model with and without CKE, using Ollama on the operator's MacBook Pro. Library procedures are mostly everyday practice (shopping, memory, sources), so the first run uses procedures chosen by hand per task (oracle) as an upper bound. Automatic selection by TF-IDF is available but chose poorly in a dry run.

## 3. Objective

**Goals**
- A stdlib-only harness `python3 -m cke.bench` that runs variants A, B and C on the same items and reports accuracy and exact McNemar p-values.
- Resumable runs: results are appended per call; a rerun skips finished calls.
- A first run: Qwen 3.5 4B, seven BIG-Bench Hard tasks, 40 items each.

**Out of scope**
- Changing the crawler to produce benchmark-specific procedures.
- Other benchmarks (MuSR, AGIEval, calibration, cognitive-bias sets). They can reuse the harness later.
- Automatic procedure retrieval good enough for production use.

**Success criteria**
- One table per run: accuracy of A, B and C per task and overall, B−A and B−C with p-values.
- The same command reproduces the same item sample and procedure selection.

## 4. Artefact Inventory

**System**

| Artefact | State |
|---|---|
| `cke/bench.py`: procedure loading (read-only), selection (oracle or TF-IDF, length-matched placebo), prompts, scoring, McNemar, run/report CLI | to create |
| `bench/bbh-oracle.json`: hand-picked procedures per task | to create |
| `tests/test_bench.py` | to create |

**Data**

| Artefact | State |
|---|---|
| `data/bench/bbh/*.json`: BIG-Bench Hard tasks from github.com/suzgunmirac/BIG-Bench-Hard (not committed) | to create |
| `data/bench/runs/<run>/meta.json`, `results.jsonl`, `summary.json` (not committed) | to create |

**Organization**

| Artefact | State |
|---|---|
| Ollama on the operator's MacBook Pro (`10.10.11.53:11434`), model `qwen3.5:4b-mlx` | exists |

## 5. Functional Domain Changes

**State**
- None in the CKE database. The harness only reads it.

**Rules**
- Variant A: task + instruction. B: two procedures + task + instruction. C: two other procedures whose combined length is closest to B's, picked from the least relevant ones, + task + instruction. B and C use the same framing ("procedures that may help").
- Instruction for all variants: think briefly step by step, end with `Answer: <answer>`.
- Temperature 0, seed 0, thinking mode off, context 8192 tokens.
- Scoring: the last `Answer:` line; letter options match `(B)`, `B` or `(B) text`; for Yes/No targets, True/False count as Yes/No. A missing answer is wrong and counted separately.
- Items: a fixed random sample per task from `--seed`.

**Resilience**
- A failed call is recorded with its error and retried on the next run. A rerun with different settings into the same output directory is refused.

**Data**
- Each result row keeps the full response, token counts and duration, so any score can be audited.

## 6. Critical Path

**Goal.** A trustworthy B−A and B−C difference for one small model.

**Minimum scope.** Library → selection → three prompts per item → model → scoring → paired statistics.

**Order of evidence.**
1. Unit tests: extraction, scoring, McNemar, selection, resumable run with a fake model.
2. Smoke run: 2 items per task on the real model.
3. Full run: 40 items per task.

**Completion condition.** The full run's table is recorded in the changelog.

## 7. Control Gates

| Gate | Pass condition | Verification | Blocks | Negative gate |
|---|---|---|---|---|
| Unit | Harness tests pass | `bash scripts/ci.sh test` (`tests/test_bench.py`) | Smoke | No test calls a model |
| Smoke | 42 calls complete without errors | `--n 2` run | Full | — |
| Full | 840 calls complete; summary written | `python3 -m cke.bench report <run>` | — | No call has an unresolved error |

## 8. Expected Outcome

**Direct effect.** A measured answer to "do CKE procedures help a 4B model reason?", per task.

**Measurable effect.** Accuracy differences in percentage points with p-values. With 280 paired items, only differences of several points will be significant.

**Side effects.** None on the crawl. The run uses the MacBook's GPU for about two hours.

**Rollback.** Delete `cke/bench.py`, `bench/` and the test.

## 9. Additional Information

**Rejected alternatives**
- lm-evaluation-harness: it covers the tasks but not per-task procedure selection or the placebo variant without custom code.
- A chain-of-thought-only control instead of the placebo: all variants already ask for brief step-by-step reasoning, so the placebo isolates content.

**Technical debt**
- Oracle selection is an upper bound picked by one person. A fair automatic selection is still needed.
- BIG-Bench Hard may be in the model's training data. It affects all variants equally.

**External dependencies**
- Ollama reachable on the network; BIG-Bench Hard JSON files.

**Sources and questions**
- Suzgun et al., "Challenging BIG-Bench Tasks and Whether Chain-of-Thought Can Solve Them" (2022).
- Open: whether the crawler should target reasoning skills that a benchmark can measure.
