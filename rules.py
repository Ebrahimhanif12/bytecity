"""Night Watch - evaluates the live compiled ruleset for one money-out event (step 4).

Compiled rules come from compiler.py, already filtered (enabled only) and sorted
(priority ascending, ties by id in codepoint order) - Rule Language 1.2.
"""
import unicodedata
from dataclasses import dataclass

import features
from features import json_type

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


@dataclass
class EvalResult:
    decision: str
    reason_codes: list
    matched_rules: list   # rule ids, in evaluation order
    freeze: bool          # a matched DECLINE rule asked for a freeze
    facts: dict


def evaluate(ruleset, event: dict, night) -> EvalResult:
    """Problem Statement 10.2 step 4."""
    # Facts output: every built-in/feature an enabled rule reads (Problem Statement 8.2).
    facts = features.facts_for(ruleset, event, night)

    def lookup(name):
        if name in facts:
            return facts[name]
        return features.get_fact(name, event, night)  # event.* or unknown (-> None)

    matched = []
    for rule in ruleset.rules:
        if matches(rule["when"], lookup):
            matched.append(rule)
            if rule["stop"]:  # Rule Language 1.2: a matching stop rule ends evaluation
                break
    return combine(matched, ruleset.default, facts)


# =============================================================================
# Conditions   (Rule Language 1.3)
# =============================================================================

def matches(cond, lookup) -> bool:
    """True or false, never an error. Empty all is true, empty any is false."""
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(matches(c, lookup) for c in cond["all"])   # all([]) is True
    if "any" in cond:
        return any(matches(c, lookup) for c in cond["any"])   # any([]) is False
    if "not" in cond:
        return not matches(cond["not"], lookup)
    if "fact" in cond:
        return leaf(lookup(cond["fact"]), cond.get("op"), cond.get("value"))
    return False


# =============================================================================
# Operators   (Rule Language 1.4)
# =============================================================================

def is_number(v) -> bool:
    return json_type(v) == "number"  # booleans are not numbers


def strict_equal(a, b) -> bool:
    """JSON equality: same type required, so true != 1 and "7" != 7 (Python says True == 1)."""
    if json_type(a) != json_type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(strict_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(strict_equal(a[k], b[k]) for k in a)
    return a == b


def fold(s: str) -> str:
    """contains_any: Unicode NFC normalization and lower-casing."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", s).lower())


def leaf(fact, op, value) -> bool:
    # is_missing is the only operator that is true on a missing/null fact.
    if op == "is_missing":
        return fact is None
    # Rule Language 1.4: for every other operator, a missing or null fact -> false.
    # This includes neq and not_in. A surrounding "not" may turn it into true.
    if fact is None:
        return False

    if op in ("eq", "neq"):
        # Same JSON type as the fact, else false (for neq too).
        if json_type(fact) != json_type(value):
            return False
        equal = strict_equal(fact, value)
        return equal if op == "eq" else not equal

    if op in ("gt", "gte", "lt", "lte"):
        # Numeric comparison: both sides must be numbers, never booleans.
        if not is_number(fact) or not is_number(value):
            return False
        if op == "gt":
            return fact > value
        if op == "gte":
            return fact >= value
        if op == "lt":
            return fact < value
        return fact <= value

    if op in ("in", "not_in"):
        # An element of a different type never equals the fact. Empty list: in false, not_in true.
        if not isinstance(value, list):
            return False
        found = any(strict_equal(fact, element) for element in value)
        return found if op == "in" else not found

    if op == "contains_any":
        # Fact must be a string. Empty list false. "" matches any present string.
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        haystack = fold(fact)
        return any(isinstance(e, str) and fold(e) in haystack for e in value)

    return False  # unknown operator


# =============================================================================
# Combining matched rules
# =============================================================================

def combine(matched: list, default: dict, facts: dict | None = None) -> EvalResult:
    """Combine the matched rules into one result.

    - no rule matched      -> the ruleset default
    - decision             -> the most severe: DECLINE > HOLD > APPROVE
    - reason_codes         -> reasons of the matched rules in evaluation order,
                              without duplicates, "NONE" dropped unless it is the only one
    - freeze               -> any matched DECLINE rule has freeze true (Problem Statement 10.2 step 6)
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