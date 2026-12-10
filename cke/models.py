"""Provider-independent validation and canonical JSON. No application or I/O imports."""
from __future__ import annotations

import hashlib
import json
import math
import re

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
STATUSES = ("candidate", "testing", "validated", "rejected", "inconclusive", "deprecated")


class Conflict(ValueError):
    """A stale revision or immutable-content conflict."""


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def identifier(value, field="id"):
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValueError(f"{field}: expected 1–64 letters, digits, underscores or hyphens")
    return value


def text(value, field, limit=12000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{field}: expected nonempty text of at most {limit} characters")
    return value.strip()


def integer(value, field, lo, hi):
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{field}: expected an integer {lo}–{hi}")
    return value


def number(value, field, lo, hi):
    if type(value) not in (int, float) or not math.isfinite(value) or not lo <= value <= hi:
        raise ValueError(f"{field}: expected a finite number {lo}–{hi}")
    return value


def strings(value, field, required=False):
    if not isinstance(value, list) or len(value) > 40 or (required and not value):
        raise ValueError(f"{field}: expected {'1–40' if required else '0–40'} text items")
    return [text(item, field, 4000) for item in value]


def recipe(value):
    if not isinstance(value, dict):
        raise ValueError("recipe: expected an object")
    if type(value.get("schema_version")) is not int or value.get("schema_version") != 1 or value.get("language") != "en":
        raise ValueError("recipe requires schema_version 1 and language en")
    applicability = value.get("applicability")
    if not isinstance(applicability, dict):
        raise ValueError("applicability: expected when and unless lists")
    out = {
        "schema_version": 1,
        "id": identifier(value.get("id")),
        "revision": integer(value.get("revision"), "revision", 1, 1000000),
        "language": "en",
        "name": text(value.get("name"), "name", 200),
        "domain_id": identifier(value.get("domain_id"), "domain_id"),
        "subdomain_id": None,
        "purpose": text(value.get("purpose"), "purpose", 4000),
        "applicability": {"when": strings(applicability.get("when"), "when", True),
                          "unless": strings(applicability.get("unless", []), "unless")},
        "steps": strings(value.get("steps"), "steps", True),
        "verification": strings(value.get("verification"), "verification", True),
        "limitations": strings(value.get("limitations", []), "limitations"),
        "relations": value.get("relations", []),
        "provenance": value.get("provenance", []),
        "change": value.get("change"),
        "validation_status": "candidate",
        "tier": value.get("tier", "free"),
    }
    # Older library revisions remain valid; all new crawl outputs require an example.
    if "example" in value:
        out["example"] = example(value["example"])
    if value.get("subdomain_id") is not None:
        out["subdomain_id"] = identifier(value["subdomain_id"], "subdomain_id")
    if out["tier"] not in ("free", "premium", "enterprise"):
        raise ValueError("tier: expected free, premium or enterprise")
    if not isinstance(out["relations"], list) or len(out["relations"]) > 100:
        raise ValueError("relations: expected at most 100 relations")
    for relation in out["relations"]:
        if not isinstance(relation, dict) or relation.get("kind") not in (
                "requires", "complements", "conflicts_with", "specializes", "merged_from", "supersedes"):
            raise ValueError("invalid recipe relation")
        identifier(relation.get("recipe_id"), "related recipe_id")
        integer(relation.get("revision"), "related revision", 1, 1000000)
    if not isinstance(out["provenance"], list) or not out["provenance"] or len(out["provenance"]) > 100:
        raise ValueError("provenance: expected 1–100 source records")
    for source in out["provenance"]:
        if not isinstance(source, dict):
            raise ValueError("provenance: expected source objects")
        text(source.get("kind"), "provenance kind", 100)
    change = out["change"]
    if not isinstance(change, dict) or change.get("previous_revision") != (
            None if out["revision"] == 1 else out["revision"] - 1):
        raise ValueError("change.previous_revision must reference the preceding revision")
    text(change.get("reason"), "change reason", 4000)
    if len(dumps(out)) > 100000:
        raise ValueError("recipe too large")
    return out


def example(value):
    if not isinstance(value, dict):
        raise ValueError("example: expected situation, application and result")
    return {key: text(value.get(key), "example." + key, 4000) for key in ("situation", "application", "result")}


def runtime_recipe(document):
    """Only actionable content goes to the small model, using the host's renderer."""
    conditions = document["applicability"]
    when = "; ".join(conditions["when"])
    if conditions["unless"]:
        when += ". Do not apply when: " + "; ".join(conditions["unless"])
    steps = [document["purpose"]] + document["steps"]
    steps += ["Verify: " + item for item in document["verification"]]
    steps += ["Limitation: " + item for item in document["limitations"]]
    if document.get("example"):
        steps += ["Example — " + key + ": " + document["example"][key] for key in ("situation", "application", "result")]
    return {"id": document["id"], "title": document["name"], "when_to_use": when, "steps": steps}
