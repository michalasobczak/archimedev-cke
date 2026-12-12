"""Paired A/B/C benchmark: does the CKE library help a small model reason? (spec 004)

Each benchmark item runs in three variants with the same model and settings:

* ``A`` – the task alone,
* ``B`` – the task plus the procedures most relevant to the task (selected per task),
* ``C`` – the task plus the same number of the least relevant procedures (length placebo).

``B`` vs ``A`` shows the total effect, ``B`` vs ``C`` the effect of relevant content beyond a
longer prompt. Significance: exact McNemar test on paired item outcomes.

Usage::

    python3 -m cke.bench run --ollama http://HOST:11434 --model qwen3.5:4b-mlx \\
        --tasks data/bench/bbh --n 40 --out data/bench/runs/qwen35-4b
    python3 -m cke.bench report data/bench/runs/qwen35-4b

Results are appended to ``results.jsonl``; a rerun resumes and skips finished calls. Network
failures (host asleep, Wi-Fi roaming) are retried with backoff for ``--retry-for`` seconds per call
before the call is recorded as an error.
"""
from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import random
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from typing import Dict, List, Optional, Tuple

VARIANTS = ("A", "B", "C")
INSTRUCTION = "Think step by step, briefly. End with a final line exactly in the form: Answer: <answer>"
PREAMBLE = "Here are cognitive procedures that may help with the task.\n\n{recipes}\n\n---\n\n"
WORD_RE = re.compile(r"[a-z]{3,}")
STOP = set("the and for that with this from you your are not but was were have has had can will what which "
           "who whom when where how why does did one two all any each other into than then them they their "
           "there these those its also only more most such very same some about after before both".split())


# ---------------------------------------------------------------- procedures and selection

def load_procedures(db_path: str) -> List[dict]:
    """Current revision of each active procedure, read-only."""
    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        docs = [json.loads(r[0]) for r in con.execute(
            "SELECT v.document FROM cke_recipes r JOIN cke_recipe_versions v "
            "ON v.recipe_id = r.id AND v.revision = r.current_revision ORDER BY r.id")]
    finally:
        con.close()
    merged = {(rel["recipe_id"], rel["revision"]) for d in docs for rel in d.get("relations", [])
              if rel["kind"] == "merged_from" and rel["recipe_id"] != d["id"]}
    return [d for d in docs if (d["id"], d["revision"]) not in merged]


def render_procedure(doc: dict) -> str:
    steps = "\n".join(f"{i}. {s}" for i, s in enumerate(doc["steps"], 1))
    checks = "\n".join(f"- {v}" for v in doc.get("verification", []))
    return f"### {doc['name']}\nPurpose: {doc['purpose']}\nSteps:\n{steps}\nCheck:\n{checks}"


def _tokens(text: str) -> List[str]:
    return [w for w in WORD_RE.findall(text.lower()) if w not in STOP]


def _procedure_text(doc: dict) -> str:
    app = doc.get("applicability", {})
    return " ".join([doc["name"], doc["purpose"], *app.get("when", []), *doc["steps"]])


def select(procedures: List[dict], task_text: str, k: int,
           chosen: Optional[List[dict]] = None) -> Tuple[List[dict], List[dict], List[float]]:
    """TF-IDF cosine between the task and each procedure: top ``k`` (B, unless ``chosen`` by hand)
    and ``k`` of the least relevant procedures whose length matches B (C)."""
    docs = [Counter(_tokens(_procedure_text(p))) for p in procedures]
    df = Counter(w for d in docs for w in d)
    n = len(docs)
    idf = {w: math.log((1 + n) / (1 + c)) + 1 for w, c in df.items()}

    def vec(counts):
        v = {w: c * idf.get(w, math.log(1 + n) + 1) for w, c in counts.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {w: x / norm for w, x in v.items()}

    q = vec(Counter(_tokens(task_text)))
    scores = [sum(q.get(w, 0) * x for w, x in vec(d).items()) for d in docs]
    order = sorted(range(n), key=lambda i: (-scores[i], procedures[i]["id"]))
    top = chosen if chosen else [procedures[i] for i in order[:k]]
    k = len(top)
    target = sum(len(render_procedure(p)) for p in top)
    pool = [procedures[i] for i in order[-4 * k:] if procedures[i] not in top]
    # Among the least relevant, take the k whose combined length is closest to the relevant ones.
    pool.sort(key=lambda p: p["id"])
    best, best_gap = pool[:k], float("inf")
    rng = random.Random(0)
    for _ in range(500):
        pick = rng.sample(pool, k)
        gap = abs(sum(len(render_procedure(p)) for p in pick) - target)
        if gap < best_gap:
            best, best_gap = sorted(pick, key=lambda p: p["id"]), gap
    return top, best, [round(scores[procedures.index(p)], 4) for p in top]


# ---------------------------------------------------------------- tasks, prompts, scoring

def load_tasks(path: str, n: int, seed: int) -> Dict[str, List[dict]]:
    tasks = {}
    for name in sorted(os.listdir(path)):
        if not name.endswith(".json"):
            continue
        with open(os.path.join(path, name), encoding="utf-8") as fh:
            examples = json.load(fh)["examples"]
        rng = random.Random(f"{seed}:{name}")
        idx = sorted(rng.sample(range(len(examples)), min(n, len(examples))))
        tasks[name[:-5]] = [dict(examples[i], index=i) for i in idx]
    return tasks


def prompt(question: str, procedures: Optional[List[dict]]) -> str:
    head = PREAMBLE.format(recipes="\n\n".join(render_procedure(p) for p in procedures)) if procedures else ""
    return f"{head}{question.strip()}\n\n{INSTRUCTION}"


def extract(text: str) -> Optional[str]:
    found = re.findall(r"answer\s*[:：]\s*(.+)", text or "", flags=re.I)
    if not found:
        return None
    answer = found[-1].strip()
    while True:
        trimmed = answer.strip("*`_ ").rstrip(".").strip()
        if trimmed == answer:
            return answer or None
        answer = trimmed


def correct(answer: Optional[str], target: str) -> bool:
    if answer is None:
        return False
    a, t = answer.lower().strip(), target.lower().strip()
    letter = re.fullmatch(r"\(([a-r])\)", t)
    if letter:
        m = re.match(r"\(?([a-r])\)?(?:$|[\s.:)])", a)
        return bool(m) and m.group(1) == letter.group(1)
    a = re.sub(r"[*`\"'.]", "", a).strip()
    first = re.findall(r"[a-z]+", a)[:1]
    same = {"yes": {"yes", "true"}, "no": {"no", "false"}}.get(t, {t})
    return a in same or bool(first) and first[0] in same


def mcnemar(b_only: int, a_only: int) -> float:
    """Exact two-sided McNemar p-value from the discordant pairs."""
    n = b_only + a_only
    if n == 0:
        return 1.0
    k = min(b_only, a_only)
    p = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * p)


# ---------------------------------------------------------------- model

def chat(host: str, model: str, text: str, *, timeout: float, num_ctx: int, think: bool) -> dict:
    body = json.dumps({"model": model, "stream": False, "think": think,
                       "options": {"temperature": 0, "seed": 0, "num_ctx": num_ctx},
                       "messages": [{"role": "user", "content": text}]}).encode()
    req = urllib.request.Request(host.rstrip("/") + "/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def retryable(error: Exception) -> bool:
    """Network-level failures worth waiting out; HTTP 4xx and bad payloads are not."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500
    return isinstance(error, (urllib.error.URLError, OSError, http.client.HTTPException))


def chat_retrying(host: str, model: str, text: str, *, retry_for: float, **kw) -> dict:
    deadline = time.monotonic() + retry_for
    delay = 5.0
    while True:
        try:
            return chat(host, model, text, **kw)
        except Exception as error:  # noqa: BLE001 – classified below
            if not retryable(error) or time.monotonic() + delay > deadline:
                raise
            print(f"cke bench: {host} unreachable ({error}); retrying in {delay:.0f} s", file=sys.stderr, flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 60.0)


# ---------------------------------------------------------------- run and report

def run(args) -> int:
    os.makedirs(args.out, exist_ok=True)
    procedures = load_procedures(args.db)
    tasks = load_tasks(args.tasks, args.n, args.seed)
    oracle = {}
    if args.oracle:
        with open(args.oracle, encoding="utf-8") as fh:
            oracle = {t: ids for t, ids in json.load(fh).items() if not t.startswith("_")}
    plan = {}
    for task, items in tasks.items():
        text = task.replace("_", " ") + " " + " ".join(i["input"] for i in items[:5])
        chosen = None
        if args.oracle:
            if task not in oracle:
                print(f"cke bench: no oracle procedures for {task}", file=sys.stderr)
                return 2
            chosen = []
            for prefix in oracle[task]:
                match = [p for p in procedures if p["id"].split("-", 1)[-1].startswith(prefix)]
                if len(match) != 1:
                    print(f"cke bench: oracle id {prefix} matches {len(match)} procedures", file=sys.stderr)
                    return 2
                chosen.append(match[0])
        top, placebo, scores = select(procedures, text, args.k, chosen)
        plan[task] = {"B": [p["id"] for p in top], "C": [p["id"] for p in placebo], "scores": scores,
                      "B_names": [p["name"] for p in top], "C_names": [p["name"] for p in placebo]}
    by_id = {p["id"]: p for p in procedures}
    meta = {"selection_mode": "oracle" if args.oracle else "tfidf", "model": args.model, "ollama": args.ollama, "n": args.n, "k": args.k, "seed": args.seed,
            "think": args.think, "num_ctx": args.num_ctx, "procedures": len(procedures), "selection": plan}
    meta_path = os.path.join(args.out, "meta.json")
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as fh:
            old = json.load(fh)
        same = ("model", "n", "k", "seed", "think", "selection_mode")
        if {k: old.get(k) for k in same} != {k: meta[k] for k in same}:
            print("cke bench: settings differ from the existing run in --out", file=sys.stderr)
            return 2
        meta["selection"] = old["selection"]  # keep the original selection when resuming
        plan = old["selection"]
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1, ensure_ascii=False)

    results_path = os.path.join(args.out, "results.jsonl")
    done = set()
    if os.path.exists(results_path):
        with open(results_path, encoding="utf-8") as fh:
            done = {(r["task"], r["index"], r["variant"]) for r in map(json.loads, fh) if not r.get("error")}
    total = sum(len(v) for v in tasks.values()) * len(VARIANTS)
    count = len(done)
    with open(results_path, "a", encoding="utf-8") as out:
        for task, items in tasks.items():
            for item in items:
                for variant in VARIANTS:
                    if (task, item["index"], variant) in done:
                        continue
                    procs = None if variant == "A" else [by_id[i] for i in plan[task][variant]]
                    text = prompt(item["input"], procs)
                    started = time.time()
                    row = {"task": task, "index": item["index"], "variant": variant, "target": item["target"],
                           "prompt_chars": len(text)}
                    try:
                        reply = chat_retrying(args.ollama, args.model, text, retry_for=args.retry_for,
                                              timeout=args.timeout, num_ctx=args.num_ctx, think=args.think)
                        content = reply["message"]["content"]
                        answer = extract(content)
                        row.update(answer=answer, correct=correct(answer, item["target"]), response=content,
                                   prompt_tokens=reply.get("prompt_eval_count"),
                                   output_tokens=reply.get("eval_count"))
                    except Exception as error:  # noqa: BLE001 – recorded and retried on the next run
                        row.update(error=str(error)[:500])
                    row["duration_s"] = round(time.time() - started, 2)
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")
                    out.flush()
                    count += 1
                    if count % 21 == 0 or row.get("error"):
                        print(f"cke bench: {count}/{total} {task}#{item['index']} {variant} "
                              f"{'ERROR ' + row['error'] if row.get('error') else row['correct']}", flush=True)
    return report(args.out)


def load_results(out: str) -> Dict[Tuple[str, int, str], dict]:
    rows = {}
    with open(os.path.join(out, "results.jsonl"), encoding="utf-8") as fh:
        for row in map(json.loads, fh):
            if not row.get("error"):
                rows[(row["task"], row["index"], row["variant"])] = row
    return rows


def summarize(rows) -> dict:
    keys = sorted({(t, i) for t, i, _ in rows if all((t, i, v) in rows for v in VARIANTS)})
    tasks = sorted({t for t, _ in keys})

    def stats(subset):
        acc = {v: sum(rows[(t, i, v)]["correct"] for t, i in subset) / max(1, len(subset)) for v in VARIANTS}
        out = {"n": len(subset), "accuracy": {v: round(a, 4) for v, a in acc.items()},
               "no_answer": {v: sum(rows[(t, i, v)]["answer"] is None for t, i in subset) for v in VARIANTS}}
        for x, y in (("B", "A"), ("B", "C"), ("C", "A")):
            xo = sum(rows[(t, i, x)]["correct"] and not rows[(t, i, y)]["correct"] for t, i in subset)
            yo = sum(rows[(t, i, y)]["correct"] and not rows[(t, i, x)]["correct"] for t, i in subset)
            out[f"{x}_vs_{y}"] = {"delta_pp": round(100 * (acc[x] - acc[y]), 1), f"{x}_only": xo,
                                  f"{y}_only": yo, "p": round(mcnemar(xo, yo), 4)}
        return out

    return {"overall": stats(keys), "tasks": {t: stats([k for k in keys if k[0] == t]) for t in tasks}}


def report(out: str) -> int:
    summary = summarize(load_results(out))
    with open(os.path.join(out, "meta.json"), encoding="utf-8") as fh:
        meta = json.load(fh)
    summary["meta"] = {k: v for k, v in meta.items() if k != "selection"}
    with open(os.path.join(out, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1)
    lines = [f"model {meta['model']}, {meta['procedures']} procedures, k={meta['k']}, "
             f"selection={meta.get('selection_mode')}, think={meta['think']}",
             f"{'task':42} {'n':>3} {'A':>6} {'B':>6} {'C':>6} {'B-A':>6} {'p':>6} {'B-C':>6} {'p':>6}"]
    for name, s in [*summary["tasks"].items(), ("OVERALL", summary["overall"])]:
        a = s["accuracy"]
        lines.append(f"{name:42} {s['n']:>3} {a['A']:>6.1%} {a['B']:>6.1%} {a['C']:>6.1%} "
                     f"{s['B_vs_A']['delta_pp']:>+6.1f} {s['B_vs_A']['p']:>6.3f} "
                     f"{s['B_vs_C']['delta_pp']:>+6.1f} {s['B_vs_C']['p']:>6.3f}")
    print("\n".join(lines))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="cke.bench")
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--ollama", default=os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434")
    r.add_argument("--model", required=True)
    r.add_argument("--tasks", required=True, help="directory with BIG-Bench Hard task JSON files")
    r.add_argument("--db", default=os.path.join("data", "cke.sqlite3"))
    r.add_argument("--out", required=True)
    r.add_argument("--n", type=int, default=40, help="items per task")
    r.add_argument("--k", type=int, default=2, help="procedures per prompt in B and C")
    r.add_argument("--oracle", default=None, help="JSON {task: [procedure id prefixes]} chosen by hand for B")
    r.add_argument("--seed", type=int, default=0)
    r.add_argument("--think", action="store_true", help="let the model use its thinking mode")
    r.add_argument("--num-ctx", type=int, default=8192)
    r.add_argument("--timeout", type=float, default=300)
    r.add_argument("--retry-for", type=float, default=1800,
                   help="seconds to keep retrying a call on network errors (default 1800)")
    rep = sub.add_parser("report")
    rep.add_argument("out")
    args = parser.parse_args(argv)
    return run(args) if args.cmd == "run" else report(args.out)


if __name__ == "__main__":
    sys.exit(main())
