"""Read the durable history of a topic, including work carried between sessions."""
import json

from .crawler import json_reply


def activity(store, session):
    """Per-topic work in this session, independent of the UI's bounded log preview."""
    items = {t["id"]: {"requests": 0, "saved": 0, "last": 0, "gap": None} for t in session["frontier"]}
    for row in store.storage.query(
            "SELECT rowid AS seq, phase, COALESCE(item_id,json_extract(result,'$.decision.topic_id')) AS topic, "
            "json_extract(result,'$.decision.gap') AS gap,json_extract(result,'$.action') AS action, json_array_length(result,'$.added') AS added, "
            "(SELECT COUNT(*) FROM json_each(o.result,'$.outcomes') WHERE json_extract(value,'$.action')='saved') AS saved "
            "FROM cke_crawl_operations o WHERE session_id=? ORDER BY rowid", (session["id"],)):
        if row["topic"] in items:
            item = items[row["topic"]]
            item["requests"] += 1
            item["saved"] += (row["added"] or 0) + row["saved"] + (row["action"] == "saved")
            if row["gap"]:
                item["gap"] = row["gap"]
            if row["phase"] != "topic_review":
                item["last"] = row["seq"]
    return items


def _lineage(store, selected):
    parents, children = {}, {}
    for row in store.storage.query("SELECT session_id, data FROM cke_session_events WHERE type='continued' ORDER BY rowid"):
        parent, child = json.loads(row["data"])["previous_session"], row["session_id"]
        parents[child] = parent
        children.setdefault(parent, []).append(child)
    chain = [selected]
    while chain[-1] in parents:
        chain.append(parents[chain[-1]])
    chain.reverse()
    # A unique continuation can finish the case. Forks have independent outcomes.
    while len(children.get(chain[-1], [])) == 1:
        chain.append(children[chain[-1]][0])
    return chain, children.get(chain[-1], [])


def topic_case(store, session, item_id):
    with store.storage.transaction():
        item = store.item(item_id)
        if item["session_id"] != session:
            raise KeyError(item_id)
        chain, forks = _lineage(store, session)
        cases, coverage, sources, by_id = [], [], {}, {}
        current = None
        future = False
        for sid in chain:
            frontier = store.storage.query("SELECT id FROM cke_frontier WHERE session_id=? AND domain_id=?", (sid, item["domain_id"]))
            if not frontier:
                continue
            fid = frontier[0][0]
            rows = store.storage.query(
                "SELECT id,phase,status,created_at,error,result,CASE WHEN phase='extract' AND status='completed' "
                "THEN response END AS extraction FROM cke_crawl_operations "
                "WHERE session_id=? AND (item_id=? OR phase='plan') ORDER BY rowid", (sid, fid))
            for row in rows:
                phase = row["phase"]
                result = json.loads(row["result"] or "{}")
                scope = result.get("review_scope", {})
                if phase == "plan":
                    plan = result.get("decision", {})
                    if plan.get("stop") and not future and scope.get("next_catalog_offset") is None:
                        if any(t["id"] == fid for t in scope.get("pending_topics", [])):
                            coverage.append({"session": sid, "time": row["created_at"], "reason": plan["reason"]})
                    if plan.get("topic_id") != fid:
                        continue
                    current = None
                    if not future:
                        current = _case(row, sid, fid, plan)
                        cases.append(current)
                if phase == "topic_review":
                    case = sources.get(scope.get("source_operation"))
                    if case:
                        proposed = scope.get("proposed_topic", {})
                        branch = next((t for t in case["topics"] if t["operation"] == scope["source_operation"]
                                       and t["name"] == proposed.get("name")), None)
                        if branch and row["status"] == "completed":
                            if result.get("action"):
                                branch.update(status=result["action"], canonical=result.get("canonical_name"), reason=result.get("reason"))
                            elif "scope_test" in result:
                                branch.update(status="deferred", reason=result.get("reason"))
                    else:
                        continue
                else:
                    case = current
                if case is None and not future and phase in ("extract", "plan_example", "procedure_review", "procedure_compare"):
                    case = current = _case(row, sid, fid, {})
                    cases.append(case)
                if case is None:
                    continue
                case["requests"].append({"id": row["id"], "session": sid, "time": row["created_at"],
                                         "phase": phase, "status": row["status"], "error": row["error"]})
                if row["status"] != "completed":
                    continue
                if phase == "plan_example":
                    case["example"] = result.get("example")
                if phase == "extract":
                    sources[row["id"]] = case
                    _extracted(store, row, result, case, by_id)
                if phase in ("procedure_review", "procedure_compare"):
                    _review(case, by_id, result, sid, fid)
            if sid == session:
                future = True
        links = []
        for sid in forks:
            ref = store.storage.query("SELECT id FROM cke_frontier WHERE session_id=? AND domain_id=?", (sid, item["domain_id"]))
            if ref:
                links.append({"session": sid, "topic": ref[0][0]})
        return {"topic": item, "path": store.path(item), "cases": cases, "coverage": coverage, "continuations": links}


def _case(row, sid, fid, plan):
    return {"id": row["id"], "session": sid, "topic": fid, "time": row["created_at"], "gap": plan.get("gap"),
            "reason": plan.get("reason"), "example": plan.get("example"), "procedures": [], "topics": [], "requests": []}


def _extracted(store, row, result, case, by_id):
    try:
        payload = json_reply(row["extraction"])
    except ValueError:
        payload = {}
    candidates = []
    ids = result.get("proposal_ids", [])
    for index, doc in enumerate(payload.get("recipes", [])):
        proposal = {"name": doc["name"], "document": doc, "status": "awaiting_review", "reviews": []}
        case["procedures"].append(proposal)
        if index < len(ids):
            by_id[ids[index]] = proposal
        candidates.append(proposal)
    # Earlier crawls saved immediately. Use the immutable revision and match its content.
    for kind, status in (("added", "saved"), ("duplicates", "duplicate")):
        for ref in result.get(kind, []):
            doc = store.library.recipe(ref["id"], ref["revision"])
            proposal = next((p for p in candidates if p["status"] == "awaiting_review"
                             and store.signature(p["document"]) == store.signature(doc)), None)
            if proposal is None:
                proposal = {"name": doc["name"], "document": doc, "reviews": []}
                case["procedures"].append(proposal)
            proposal.update(status=status, reference=ref, canonical=doc["name"])
    children = {c["name"]: c.get("focus") for c in payload.get("subdomains", []) if isinstance(c, dict)}
    for name in result.get("proposed_topics", list(children)):
        case["topics"].append({"name": name, "focus": children.get(name), "status": "proposed", "operation": row["id"]})


def _review(case, by_id, result, sid, fid):
    scope = result.get("review_scope", {})
    outcomes = result.get("outcomes", [result] if result.get("action") else [])
    verdicts = result.get("verdicts", [result.get("verdict", {})])
    snapshots = scope.get("candidates", [scope.get("candidate", {})])
    for outcome, verdict, snapshot in zip(outcomes, verdicts, snapshots):
        cid = verdict.get("id") or snapshot.get("id")
        proposal = by_id.get(cid)
        if proposal is None:
            proposal = next((p for p in case["procedures"] if p["name"] == outcome["name"]
                             and p["status"] not in ("saved", "rejected", "duplicate")), None)
        if proposal is None:
            proposal = {"name": outcome["name"], "document": snapshot, "reviews": []}
            case["procedures"].append(proposal)
        if cid:
            by_id[cid] = proposal
        action = outcome["action"]
        if "example" in snapshot:
            proposal["document"] = snapshot
        if "step_checks" in verdict:
            proposal["reviews"].append({"steps": snapshot.get("steps", []), "checks": verdict["step_checks"],
                                        "supported": verdict.get("conclusion_supported"), "reason": verdict.get("reason"),
                                        "fix": verdict.get("fix"), "example": snapshot.get("example")})
        proposal.update(status=action, reason=outcome.get("reason"), decision_session=sid, decision_topic=fid)
        if action in ("saved", "duplicate"):
            rid = outcome.get("recipe_id") or outcome.get("duplicate_id")
            if rid:
                proposal["reference"] = {"id": rid, "revision": 1} if action == "saved" else {"id": rid}
                proposal["canonical"] = outcome.get("duplicate_name")
