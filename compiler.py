"""Night Watch - turns a ruleset (English rule texts) into compiled rules.

PHASE 1 STUB: compile_text() does not understand English yet, so every ruleset
compiles to "no rules" and every event gets the ruleset's default.

A compiled rule (Rule Language 1.1) is a dict:
    {"id": str,
     "when": condition,
     "then": {"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": str, "freeze": bool},
     "stop": bool}
"""
from dataclasses import dataclass, field


class CompileError(Exception):
    """The ruleset could not be compiled -> 422 COMPILATION_FAILED (Rule Language 1.8)."""


@dataclass
class CompiledRuleset:
    version: str | None
    default: dict                              # {"decision": ..., "reason": ...}
    rules: list = field(default_factory=list)  # enabled rules, in evaluation order


EMPTY_RULESET = CompiledRuleset(None, {"decision": "APPROVE", "reason": "NONE"}, [])


def read_default(raw: dict) -> dict:
    d = raw["default"]
    return {"decision": d["decision"], "reason": d["reason"]}


def compile_ruleset(raw: dict) -> CompiledRuleset:
    try:
        default = read_default(raw)
        raw_rules = raw["rules"]
        # Disabled rules are skipped completely (Rule Language 1.2).
        enabled = [r for r in raw_rules if r["enabled"] is True]
        # Lower priority first; ties by id in ascending codepoint order.
        enabled.sort(key=lambda r: (r["priority"], r["id"]))
    except (KeyError, TypeError) as e:
        raise CompileError(f"malformed ruleset: {e!r}")

    compiled = []
    for r in enabled:
        rule = compile_text(r["id"], r["text"])
        if rule is not None:
            compiled.append(rule)
    return CompiledRuleset(raw.get("version"), default, compiled)


def compile_text(rule_id: str, text: str):
    """PHASE 1 STUB. Phase 3 returns a compiled rule dict, or raises CompileError."""
    return None


def default_only(raw) -> CompiledRuleset:
    """The ruleset after a failed SESSION_START: no rules, only the default."""
    try:
        return CompiledRuleset(raw.get("version"), read_default(raw), [])
    except (KeyError, TypeError, AttributeError):
        return EMPTY_RULESET
