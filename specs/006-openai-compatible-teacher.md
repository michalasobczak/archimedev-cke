# 006 — OpenAI-compatible teacher connection

## 1. TL;DR

Add a crawl connection `openai` that calls any OpenAI-compatible server (llama.cpp, vLLM, LM Studio) with `POST /v1/chat/completions`. The first use is a local `qwen4-35b-a3b` with reasoning on, which replaces the paid DeepSeek model.

## 2. Abstract

**Current state.** The teacher runs through a signed-in CLI (Claude, Codex, OpenCode) or through Ollama's native API.

**Gap or problem.** The OpenCode Go monthly limit ran out on 2026-12-14. The operator has a local llama.cpp server with `qwen4-35b-a3b`, which speaks only the OpenAI API, not Ollama's `/api/chat`. The 3–4B models on the MacBook failed as teachers: their worked examples had arithmetic errors and their reviews passed every error.

**Rationale for the change.** In a test on the same flawed procedures, `qwen4-35b-a3b` with reasoning caught all three wrong worked examples, quoted each step verbatim and proposed fixes (221 s). Without reasoning it caught two of three. Real plan and extract prompts gave valid JSON with correct arithmetic in 129–156 s.

**Decision history.** 2026-12-14: the operator asked to run extraction on a local model. The MacBook models were rejected after testing. The operator then pointed to `http://10.10.12.15:8080/v1` and approved the switch.

## 3. Objective

**Goals**
- Connection `openai` with a required model id, chosen in the UI or the API like the others.
- Server address in `data/config.json` → `openai.base_url`; optional API key only in the `CKE_OPENAI_API_KEY` environment variable.
- Reasoning on, no output cap (the call timeout bounds it), Stop cancels promptly.

**Out of scope**
- Streaming, token accounting and context fitting (the Ollama executor has them).
- Different models per crawl phase.

**Success criteria**
- A live session on `qwen4-35b-a3b` saves procedures that pass the unchanged review.

## 4. Artefact Inventory

**System**

| Artefact | State |
|---|---|
| `cke/backends.py`: `OpenAICompatTeacher`, `openai_base_url()` | to create |
| `cke/integration.py`, `cke/crawler.py` (`BACKENDS`, `LOCAL_BACKENDS`), `cke/http.py`, `cke/autorun.py` | to change |
| `cke/config.py`, `cke/server.py`: `openai.base_url` → `CKE_OPENAI_BASE_URL` | to change |
| `cke/static/index.html`: "OpenAI-compatible" connection | to change |
| `tests/test_openai_backend.py` | to create |

**Data**

| Artefact | State |
|---|---|
| `data/config.json` → `openai.base_url` (not committed) | to change |
| Saved crawl configuration: `backend: openai`, `model: qwen4-35b-a3b`, `timeout_s: 600` | to change |

**Organization**

| Artefact | State |
|---|---|
| llama.cpp server `http://10.10.12.15:8080/v1`, model `qwen4-35b-a3b` (Q4_K_M, context 131072) | exists |

## 5. Functional Domain Changes

**State**
- None. Procedures keep `provenance.backend = "openai"` and the model id.

**Rules**
- Request: system and user message, temperature 0.3, `chat_template_kwargs.enable_thinking = true`, no `max_tokens`.
- Answer: `choices[0].message.content`; text up to an inline `</think>` is dropped. An empty answer is an error with its `finish_reason`.

**Resilience**
- HTTP errors, connection errors and timeouts become `BackendError`, handled by the existing crawl retry. Stop raises `Cancelled` within about 0.5 s; the abandoned request finishes in a daemon thread.

**Data**
- The config file holds no secrets.

## 6. Critical Path

**Goal.** Procedures saved by the local model.

**Minimum scope.** Config → teacher → plan → extract → review → checkpoint.

**Order of evidence.**
1. Unit tests against a local fake server.
2. Real prompts from the database: plan, extract and review of known-flawed procedures.
3. Live session.

**Completion condition.** The live session saves at least one procedure.

## 7. Control Gates

| Gate | Pass condition | Verification | Blocks | Negative gate |
|---|---|---|---|---|
| Unit | All tests pass | `bash scripts/ci.sh` | Real prompts | No test calls a real server |
| Real prompts | Review catches the known errors | dry run on stored prompts | Live | Flawed examples are not passed |
| Live | A saved procedure from `qwen4-35b-a3b` | session log, `library/` | — | — |

## 8. Expected Outcome

**Direct effect.** The crawl runs without a paid model.

**Measurable effect.** About 2–4 minutes per call, similar to DeepSeek Flash.

**Side effects.** The llama.cpp server is busy while the crawl runs.

**Rollback.** Switch the connection back in Configuration.

## 9. Additional Information

**Rejected alternatives**
- Ollama's 3–4B models on the MacBook: wrong worked examples, and reviews that pass them.
- Reasoning off: one of three wrong examples passed review.

**Technical debt**
- No context fitting: an oversized prompt fails on the server instead of being shortened.

**External dependencies**
- The llama.cpp server must be reachable from the VM.

**Sources and questions**
- Open: how much a single model reviewing its own drafts misses compared with a separate reviewer.
