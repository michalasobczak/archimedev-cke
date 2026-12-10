"""Distribute new gap investigations across the eligible parts of the catalogue."""
from collections import Counter


def choose_scope(pending, frontier, documents, history, last_extractions, parents):
    roots = {item["root_id"] for item in pending}
    saved = Counter(doc["domain_id"] for doc in documents)
    history = {item["root_id"]: history.get(item["root_id"], {}) for item in frontier}
    last = max(history.values(), key=lambda turn: turn.get("sequence", 0))
    current = last.get("round", 0)
    rotation = [r for r in roots if history[r].get("round") != current or history[r].get("mode") != "rotation"]
    mode = last.get("mode")
    if mode is None or (mode == "rotation" and not rotation):
        current += 1
        mode = "catch_up"
        target = max(saved[r] for r in roots)
        rotation = roots
    else:
        target = last["target"]

    candidates = rotation
    if mode == "catch_up":
        # Freeze the target for this round so a productive batch can overshoot
        # without moving the goal for everyone else. Retry a stalled domain
        # in ordinary rotation before granting it more bonus turns.
        behind = [r for r in roots if saved[r] < target and not (
            history[r].get("round") == current and history[r].get("mode") == "catch_up"
            and history[r]["saved"] >= saved[r])]
        if behind:
            candidates = behind
        else:
            mode = "rotation"
    root = min(candidates, key=lambda r: (saved[r], history[r].get("sequence", 0), r))
    turn = {"root_id": root, "round": current, "saved": saved[root], "mode": mode, "target": target}

    def branch_path(topic):
        path = []
        while topic != root and topic is not None:
            path.append(topic)
            topic = parents.get(topic)
        return tuple(reversed(path)) if topic == root else ()

    latest = Counter()
    counts = Counter()
    for topic, visit in last_extractions.items():
        for ancestor in branch_path(topic):
            latest[ancestor] = max(latest[ancestor], visit)
    for doc in documents:
        if doc["domain_id"] == root:
            for ancestor in branch_path(doc.get("subdomain_id") or root):
                counts[ancestor] += 1

    def rank(item):
        path = branch_path(item["domain_id"])
        if not path:
            return ((last_extractions.get(root, 0), saved[root]),)
        # Compare siblings at each fork, starting immediately below the domain.
        return tuple((latest[topic], counts[topic]) for topic in path)

    candidates = [item for item in pending if item["root_id"] == root]
    best = min(map(rank, candidates))
    return turn, [item for item in candidates if rank(item) == best]
