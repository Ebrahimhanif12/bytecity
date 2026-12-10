"""Night Watch - evaluates the live compiled ruleset for one money-out event.

PHASE 1: matches() is a stub (never true), so evaluate() always returns the
ruleset's default. combine() is final and is used as-is in later phases.
"""
from dataclasses import dataclass

import features

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


@dataclass
class EvalResult:
    decision: str
    reason_codes: list
    matched_rules: list   # rule ids, in evaluation order
    freeze: bool          # a matched DECLINE rule asked for a freeze
    facts: dict


def evaluate(ruleset, event: dict, night) -> EvalResult:
    """Step 4 of the pipeline. Rules are already in evaluation order (compiler.py)."""
    facts = features.facts_for(ruleset, event, night)
    matched = []
    for rule in ruleset.rules:
        if matches(rule["when"], facts):
            matched.append(rule)
            if rule["stop"]:  # a matching stop rule ends evaluation
                break
    return combine(matched, ruleset.default, facts)


def matches(condition, facts: dict) -> bool:
    """PHASE 1 STUB. Phase 3 evaluates all / any / not / leaf conditions."""
    return False


def combine(matched: list, default: dict, facts: dict | None = None) -> EvalResult:
    """Combine the matched rules into one result.

    - no rule matched      -> the ruleset default
    - decision             -> the most severe: DECLINE > HOLD > APPROVE
    - reason_codes         -> reasons of the matched rules in evaluation order,
                              without duplicates, "NONE" dropped unless it is the only one
    - freeze               -> any matched DECLINE rule has freeze true
    """
    facts = facts if facts is not None else {}
    if not matched:
        return EvalResult(default["decision"], [default["reason"]], [], False, facts)

    decision = max((r["then"]["decision"] for r in matched), key=lambda d: SEVERITY[d])

    reasons = []
    for r in matched:
        if r["then"]["reason"] not in reasons:
            reasons.append(r["then"]["reason"])
    if len(reasons) > 1 and "NONE" in reasons:
        reasons.remove("NONE")

    freeze = any(r["then"]["decision"] == "DECLINE" and r["then"].get("freeze", False)
                 for r in matched)
    return EvalResult(decision, reasons, [r["id"] for r in matched], freeze, facts)


def explain(result: EvalResult) -> str:
    """Human-readable explanation (not scored)."""
    reasons = ", ".join(result.reason_codes)
    if result.matched_rules:
        text = f"{result.decision} by {', '.join(result.matched_rules)} ({reasons})"
    else:
        text = f"{result.decision} by the ruleset default ({reasons}); no rule matched"
    if result.facts:
        shown = ", ".join(f"{k}={_show(v)}" for k, v in result.facts.items())
        text += f"; facts: {shown}"
    return text + "."


def _show(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)
