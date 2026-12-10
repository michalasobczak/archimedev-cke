"""Hand-authored seed procedures used as fixtures by the crawler tests."""


def _recipe(key, name, domain, purpose, when, unless, steps, verification, limitations):
    return {"schema_version": 1, "id": key, "revision": 1, "language": "en", "name": name,
            "domain_id": domain, "subdomain_id": None, "purpose": purpose,
            "applicability": {"when": when, "unless": unless}, "steps": steps,
            "verification": verification, "limitations": limitations, "relations": [],
            "provenance": [{"kind": "curated_pilot", "source": "Archimedev CKE screening candidates v1"}],
            "change": {"previous_revision": None, "reason": "Initial screening candidate"},
            "validation_status": "candidate", "tier": "free"}


def library():
    return {"schema_version": 1, "recipes": [
        _recipe("cke-assumptions", "Check consequential assumptions", "epistemology",
                "Separate conclusions supported by the stated evidence from conclusions that require extra assumptions.",
                ["A task asks what must follow from incomplete information."],
                ["All relevant premises already determine a unique answer."],
                ["Write down only the premises stated in the task. Do not silently add a typical case, a causal explanation, or a missing value.",
                 "List the possible situations consistent with those premises. For a small finite problem, consider each situation explicitly.",
                 "Check the proposed conclusion in every consistent situation. If it holds in all, it is supported; if it holds in none, it is ruled out.",
                 "If both a supporting and an opposing situation remain possible, report that the conclusion is undetermined. Name the missing premise only when the answer format allows it."],
                ["Try to construct two situations that satisfy the same premises but give different conclusions."],
                ["Do not treat a plausible situation as proof. Report inconsistent premises separately when the task permits."]),
        _recipe("cke-constraints", "Decompose constraints before choosing", "problem-solving",
                "Find a feasible answer before optimizing a preference or objective.",
                ["Several requirements must hold at once, possibly with an optimization objective."],
                ["The task only asks for a description and provides no constraints to satisfy."],
                ["List the choices, their allowed values, and each mandatory requirement. Keep the objective separate from requirements.",
                 "Eliminate choices that violate an individual requirement. For a small search space, list the remaining combinations rather than guessing one attractive option.",
                 "Check every remaining combination against all requirements together. A choice that looks good individually may conflict with another choice.",
                 "Among feasible combinations, compare the stated objective. Apply the requested tie breaker exactly; do not invent a new preference."],
                ["Recheck the selected answer against every requirement and compare it with the strongest remaining feasible alternative."],
                ["Exhaustive enumeration is practical only for small spaces. Do not sacrifice a hard requirement to improve the objective."]),
        _recipe("cke-counterexample", "Search for a counterexample", "logic",
                "Test a universal claim by looking for one valid case in which it fails.",
                ["A statement claims that a rule always works over a specified set of cases."],
                ["The claim is explicitly probabilistic and does not assert that every case succeeds."],
                ["Identify the exact claim, the cases it covers, and the conditions a valid case must satisfy.",
                 "Look first at boundary cases, empty or smallest cases, and cases where two competing quantities pull in different directions.",
                 "Evaluate both sides of the claim for each candidate. Keep all given conditions fixed; a case outside the permitted domain is not a counterexample.",
                 "One valid failure disproves a universal claim. If the task asks for the smallest failure, compare all smaller permitted cases before choosing it."],
                ["Recompute the proposed failure directly. If no failure was found, distinguish a complete finite search from an incomplete search."],
                ["Several successful examples do not establish a universal claim over an unexamined domain."]),
    ]}
