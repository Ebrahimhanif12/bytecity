"""Night Watch - turns a ruleset (English rule texts) into compiled rules (Rule Language 1).

How one rule text is compiled:
  1. OUTCOME (decision, reason, freeze, stop) is read with regular expressions,
     because the desk always uses the same fixed words for it (Rule Language 1.7,
     outcome table). Only if a part cannot be found do we ask the LLM for it.
  2. CONDITION ("when") is translated by the OpenAI chat API with a fixed system
     prompt: keyword table + operators + every convention of Rule Language 1.7.
  3. The LLM output is validated (clean_condition): known operators only, unknown
     fact names become "undefined" (always missing), at most MAX_DEPTH levels.

All enabled rules of a ruleset are compiled in parallel. Results are cached by
rule text, and identical texts that are compiling right now share one API call.
If any enabled rule cannot be compiled in time -> CompileError -> 422
COMPILATION_FAILED (Rule Language 1.8).

A compiled rule (Rule Language 1.1):
    {"id": str, "when": condition,
     "then": {"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": str, "freeze": bool},
     "stop": bool}

Environment: OPENAI_API_KEY (required), OPENAI_MODEL (default gpt-4.1-mini),
OPENAI_REASONING_EFFORT (optional, only for reasoning models, e.g. "minimal").
"""
import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field

import httpx

import features

log = logging.getLogger("nightwatch.compiler")

COMPILE_DEADLINE_S = 6.0      # whole ruleset; the request must answer within 8 s
MIN_TIME_FOR_CALL_S = 0.8     # do not start an API call with less time than this left
MAX_DEPTH = 6                 # 5 levels of nesting + the leaf (Rule Language 1.1)
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_MODEL = "gpt-4.1-mini"

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}
OPERATORS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
UNDEFINED = "undefined"  # not a keyword: evaluates as missing (Rule Language 1.6 item 5)
KNOWN_FACTS = set(features.EVENT_KEYWORDS) | set(features.BUILTINS) | set(features.FEATURES)


class CompileError(Exception):
    """The ruleset could not be compiled -> 422 COMPILATION_FAILED (Rule Language 1.8)."""


class LlmError(Exception):
    """One API call failed or gave unusable output (may be retried)."""


@dataclass
class CompiledRuleset:
    version: str | None
    default: dict                              # {"decision": ..., "reason": ...}
    rules: list = field(default_factory=list)  # enabled rules, in evaluation order


EMPTY_RULESET = CompiledRuleset(None, {"decision": "APPROVE", "reason": "NONE"}, [])


# =============================================================================
# Ruleset level
# =============================================================================

def read_default(raw: dict) -> dict:
    d = raw["default"]
    return {"decision": d["decision"], "reason": d["reason"]}


def prepare(raw: dict):
    """Default + enabled rules in evaluation order (Rule Language 1.2)."""
    try:
        default = read_default(raw)
        # Disabled rules are skipped completely: never compiled, never evaluated.
        enabled = [r for r in raw["rules"] if r["enabled"] is True]
        # Lower priority first; ties by id in ascending codepoint order.
        enabled.sort(key=lambda r: (r["priority"], r["id"]))
        for r in enabled:
            if not isinstance(r["text"], str) or not isinstance(r["id"], str):
                raise TypeError("rule id/text must be strings")
    except (KeyError, TypeError, AttributeError) as e:
        raise CompileError(f"malformed ruleset: {e!r}")
    return default, enabled


async def compile_ruleset(raw: dict) -> CompiledRuleset:
    """Compile every enabled rule in parallel. Raises CompileError on any failure."""
    default, enabled = prepare(raw)
    deadline = asyncio.get_running_loop().time() + COMPILE_DEADLINE_S
    bodies = await asyncio.gather(*(compile_text(r["text"], deadline) for r in enabled),
                                  return_exceptions=True)
    for rule, body in zip(enabled, bodies):
        if isinstance(body, BaseException):
            raise CompileError(f"rule {rule['id']} not compiled: {body!r}")
    compiled = [{"id": r["id"], **body} for r, body in zip(enabled, bodies)]
    for rule in compiled:
        log.info("compiled %s: %s", rule["id"], json.dumps(rule, ensure_ascii=False))
    return CompiledRuleset(raw.get("version"), default, compiled)


def compile_ruleset_with(raw: dict, compile_one) -> CompiledRuleset:
    """Synchronous version for tests: compile_one(rule_id, text) -> compiled rule dict."""
    default, enabled = prepare(raw)
    return CompiledRuleset(raw.get("version"), default,
                           [compile_one(r["id"], r["text"]) for r in enabled])


def default_only(raw) -> CompiledRuleset:
    """The ruleset after a failed SESSION_START: no rules, only the default (Rule Language 1.8)."""
    try:
        return CompiledRuleset(raw.get("version"), read_default(raw), [])
    except (KeyError, TypeError, AttributeError):
        return EMPTY_RULESET


# =============================================================================
# Rule text level: cache + in-flight sharing
# =============================================================================

CACHE: dict[str, dict] = {}                 # rule text -> {"when", "then", "stop"}
IN_FLIGHT: dict[str, asyncio.Task] = {}     # rule text -> the task compiling it now


async def compile_text(text: str, deadline: float) -> dict:
    """Compiled body of one rule text (without id). Raises CompileError."""
    if text in CACHE:
        return CACHE[text]
    task = IN_FLIGHT.get(text)
    if task is None:  # nobody is compiling this text right now: start it
        task = asyncio.create_task(_compile_text_now(text, deadline))
        IN_FLIGHT[text] = task
        task.add_done_callback(lambda t: _finished(text, t))
    remaining = deadline - asyncio.get_running_loop().time()
    try:
        # shield: if THIS caller times out, the shared task keeps running for the others
        return await asyncio.wait_for(asyncio.shield(task), max(remaining, 0.01))
    except asyncio.TimeoutError:
        raise CompileError("compile deadline reached")


def _finished(text: str, task: asyncio.Task):
    IN_FLIGHT.pop(text, None)
    if not task.cancelled():
        task.exception()  # mark the exception as retrieved (no "never retrieved" warning)


async def _compile_text_now(text: str, deadline: float) -> dict:
    loop = asyncio.get_running_loop()
    outcome = parse_outcome(text)
    ask_for = [k for k in ("decision", "reason", "stop") if outcome[k] is None]
    if ask_for:
        log.warning("outcome parts %s not found by regex, asking the LLM: %r", ask_for, text)

    last_error = None
    correction = None  # (previous answer, what was wrong) -> sent with the retry
    for attempt in (1, 2):  # one retry if time allows
        if deadline - loop.time() < MIN_TIME_FOR_CALL_S:
            break
        data = None
        try:
            data = await ask_llm(text, ask_for, deadline, correction)
            when = clean_condition(data.get("when"))
            when = check_windows(when, text)
            decision, reason, freeze, stop = finish_outcome(outcome, data)
            body = {"when": when,
                    "then": {"decision": decision, "reason": reason, "freeze": freeze},
                    "stop": stop}
            CACHE[text] = body
            return body
        except (LlmError, CompileError) as e:
            last_error = e
            log.warning("compile attempt %d failed: %s | text: %r", attempt, e, text)
            if data is not None:  # the model answered but the answer was invalid: tell it why
                correction = (json.dumps(data, ensure_ascii=False), str(e))
    raise CompileError(f"could not compile rule text: {last_error}")


# =============================================================================
# Outcome by regex  (Rule Language 1.7, outcome table: fixed words)
# =============================================================================

REASON_PHRASES = [
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
]


def parse_outcome(text: str) -> dict:
    """{"decision", "reason", "freeze", "stop"}; None where the regex is not sure."""
    # Quoted open-text values ("hold", "Cash", ...) are data, never outcome words.
    plain = re.sub(r'"[^"]*"|“[^”]*”', " ", text)
    plain = plain.replace("’", "'").lower()
    plain = re.sub(r"\s+", " ", plain)

    # Decision: "approve it" / "hold it (for the analysts)" / "decline it"; the form may vary.
    found = set()
    if re.search(r"\bapprov\w*", plain):
        found.add("APPROVE")
    if re.search(r"\b(hold|holds|holding|held)\b", plain):
        found.add("HOLD")
    if re.search(r"\bdeclin\w*", plain):
        found.add("DECLINE")
    decision = found.pop() if len(found) == 1 else None

    reasons = {code for phrase, code in REASON_PHRASES if phrase in plain}
    reason = reasons.pop() if len(reasons) == 1 else None

    # Freeze: "and freeze the account"; not said means false.
    freeze = bool(re.search(r"\bfreez\w*|\bfrozen\b", plain))

    # Stop: "don't check any further rules" = true, "keep checking the rest" = false.
    says_stop = bool(re.search(r"\bfurther rules?\b", plain))
    says_continue = bool(re.search(r"\bcheck\w*\s+(all\s+)?the\s+rest\b", plain))
    stop = says_stop if says_stop != says_continue else None

    return {"decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


def finish_outcome(outcome: dict, data: dict):
    """Fill the parts the regex could not find from the LLM answer, and check them."""
    decision = outcome["decision"] or data.get("decision")
    reason = outcome["reason"] or data.get("reason")
    stop = outcome["stop"] if outcome["stop"] is not None else data.get("stop")
    if decision not in DECISIONS or reason not in REASONS or not isinstance(stop, bool):
        raise LlmError(f"outcome incomplete: {decision!r} {reason!r} {stop!r}")
    freeze = outcome["freeze"] and decision == "DECLINE"  # freeze exists only on DECLINE rules
    return decision, reason, freeze, stop


# =============================================================================
# Validation of the LLM condition  (Rule Language 1.1, 1.3, 1.4)
# =============================================================================

def clean_condition(cond, depth: int = 1):
    if depth > MAX_DEPTH:
        raise CompileError("condition nested too deep")
    if not isinstance(cond, dict):
        raise CompileError(f"condition is not an object: {cond!r}")

    if "fact" in cond or "op" in cond:  # a leaf
        op, fact = cond.get("op"), cond.get("fact")
        if op not in OPERATORS:
            raise CompileError(f"unknown operator {op!r}")
        if not isinstance(fact, str):
            raise CompileError(f"leaf without fact: {cond!r}")
        if fact not in KNOWN_FACTS and fact != UNDEFINED:
            log.warning("LLM used unknown fact %r -> %s", fact, UNDEFINED)
            fact = UNDEFINED  # anything the table does not define counts as missing
        if "value" not in cond and op != "is_missing":
            raise CompileError(f"leaf without value: {cond!r}")
        value = cond.get("value")
        if op in ("in", "not_in", "contains_any") and not isinstance(value, list):
            raise CompileError(f"{op} needs a list: {cond!r}")
        return {"fact": fact, "op": op, "value": value}

    groups = [k for k in ("all", "any", "not") if k in cond]
    if len(groups) > 1:  # e.g. {"any": [], "all": []}: never valid, the retry explains why
        raise CompileError(
            f"the node {json.dumps(cond, ensure_ascii=False)} has {len(groups)} group keys "
            f"({', '.join(groups)}); every group node must have exactly ONE key: \"all\", "
            f"\"any\" or \"not\". Put several groups as separate children inside an outer "
            f"\"all\" or \"any\" list, e.g. {{\"any\": [{{\"fact\": ...}}, {{\"all\": []}}]}}")
    if not groups:
        raise CompileError(f"bad condition node: {cond!r}")
    kind = groups[0]
    if kind == "not":
        return {"not": clean_condition(cond["not"], depth + 1)}
    children = cond[kind]
    if not isinstance(children, list):
        raise CompileError(f"{kind} needs a list")
    cleaned = [clean_condition(c, depth + 1) for c in children]
    if len(cleaned) == 1:
        return cleaned[0]  # all/any of exactly one child is that child
    return {kind: cleaned}


# =============================================================================
# Window check  (Rule Language 1.6 item 5, 1.7 "Numbers")
# =============================================================================
# The desk says numbers in digits exactly as in the rule, never rounded. So a
# windowed feature (f.out_count_10m, f.card_max_120m, ...) is only right if the
# text names that window: "<N> minute(s)", not "<N> minutes ago" (that is a
# "minutes since" threshold). If the text's window is not one the table defines
# (e.g. failed logins in 15 minutes), the model may snap it to a nearby keyword
# (f.failed_logins_20m): the window number is then not in the text, and the
# fact becomes "undefined" (missing), as Rule Language 1.6 item 5 requires.

WINDOW_IN_KEYWORD = re.compile(r"^f\.\w+?_(\d+)m(?:_inc)?$")


def window_of(fact: str) -> int | None:
    """The window in minutes encoded in a feature keyword, or None (no window)."""
    if fact not in features.FEATURES:
        return None
    match = WINDOW_IN_KEYWORD.match(fact)
    return int(match.group(1)) if match else None


def text_names_window(text: str, minutes: int) -> bool:
    plain = re.sub(r'"[^"]*"|\u201c[^\u201d]*\u201d', " ", text)  # quoted values are data
    pattern = rf"(?<![\d.,-]){minutes}[\s-]*minutes?\b(?!\s+ago)"
    return re.search(pattern, plain, flags=re.IGNORECASE) is not None


def check_windows(cond, text: str):
    """Replace every windowed feature whose window the text does not name by "undefined"."""
    if "fact" in cond:
        minutes = window_of(cond["fact"])
        if minutes is not None and not text_names_window(text, minutes):
            log.warning("text does not name a %d-minute window: %s -> %s",
                        minutes, cond["fact"], UNDEFINED)
            return {**cond, "fact": UNDEFINED}
        return cond
    if "not" in cond:
        return {"not": check_windows(cond["not"], text)}
    kind = "all" if "all" in cond else "any"
    return {kind: [check_windows(c, text) for c in cond[kind]]}


# =============================================================================
# OpenAI chat completions call (plain httpx, no SDK)
# =============================================================================

_client: httpx.AsyncClient | None = None
OPTIONAL_PARAMS = ("temperature", "response_format", "reasoning_effort")
DROPPED_PARAMS: set[str] = set()  # parameters the model rejected once: never sent again


def http_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=10.0)
    return _client


async def ask_llm(text: str, ask_for: list, deadline: float, correction=None) -> dict:
    """One API call. `correction` = (previous answer, error) makes the model fix its answer."""
    user = f"Rule text:\n{text}"
    if ask_for:
        extra = {"decision": '"decision": "APPROVE" | "HOLD" | "DECLINE"',
                 "reason": '"reason": one of ' + ", ".join(sorted(REASONS)),
                 "stop": '"stop": true ("don\'t check any further rules") or false '
                         '("keep checking the rest")'}
        user += ("\n\nBesides \"when\", also put these keys in the JSON object, taken from the "
                 "outcome of the rule: " + "; ".join(extra[k] for k in ask_for) + ".")
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + FEW_SHOT + [
        {"role": "user", "content": user}]
    if correction is not None:
        previous, error = correction
        messages += [
            {"role": "assistant", "content": previous},
            {"role": "user", "content":
                f"That answer is invalid: {error}\n"
                "Translate the same rule text again and return the corrected JSON object. "
                "Every node is exactly one of {\"fact\", \"op\", \"value\"}, {\"all\": [...]}, "
                "{\"any\": [...]} or {\"not\": ...}; never two group keys in one object."}]
    return await post_chat(messages, deadline)


async def post_chat(messages: list, deadline: float) -> dict:
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise LlmError("OPENAI_API_KEY is not set")
    payload = {"model": os.environ.get("OPENAI_MODEL") or DEFAULT_MODEL,
               "messages": messages,
               "temperature": 0,
               "response_format": {"type": "json_object"}}
    effort = os.environ.get("OPENAI_REASONING_EFFORT")
    if effort:
        payload["reasoning_effort"] = effort
    for p in DROPPED_PARAMS:
        payload.pop(p, None)

    loop = asyncio.get_running_loop()
    for _ in range(len(OPTIONAL_PARAMS) + 1):
        remaining = deadline - loop.time()
        if remaining < 0.2:
            raise LlmError("no time left for the API call")
        try:
            response = await http_client().post(
                OPENAI_URL, json=payload, timeout=remaining,
                headers={"Authorization": f"Bearer {key}"})
        except httpx.HTTPError as e:
            raise LlmError(f"HTTP error: {type(e).__name__}: {e}")
        if response.status_code == 200:
            try:
                content = response.json()["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError, TypeError):
                raise LlmError(f"unexpected API answer: {response.text[:300]}")
            return parse_json_content(content)
        log.warning("OpenAI API error %s: %s", response.status_code, response.text[:500])
        rejected = rejected_param(response, payload)
        if response.status_code == 400 and rejected:
            log.warning("model rejected %r: retrying without it", rejected)
            DROPPED_PARAMS.add(rejected)
            payload.pop(rejected)
            continue
        raise LlmError(f"API status {response.status_code}")
    raise LlmError("API kept rejecting parameters")


def rejected_param(response, payload: dict) -> str | None:
    """Which optional parameter the API complained about, if any."""
    try:
        error = response.json().get("error") or {}
    except ValueError:
        error = {}
    param = error.get("param")
    if param in OPTIONAL_PARAMS and param in payload:
        return param
    message = str(error.get("message", "")) + " " + response.text
    for p in OPTIONAL_PARAMS:
        if p in payload and p in message:
            return p
    return None


def parse_json_content(content) -> dict:
    """The model's JSON object (tolerates ```json fences if response_format was dropped)."""
    if not isinstance(content, str):
        raise LlmError("empty model answer")
    start, end = content.find("{"), content.rfind("}")
    if start < 0 or end < start:
        raise LlmError(f"no JSON object in answer: {content[:200]!r}")
    try:
        data = json.loads(content[start:end + 1])
    except ValueError as e:
        raise LlmError(f"invalid JSON from model: {e}")
    if not isinstance(data, dict):
        raise LlmError("model answer is not an object")
    return data


# =============================================================================
# The prompt: keyword table + operators + Rule Language 1.7 conventions
# =============================================================================

SYSTEM_PROMPT = r"""You translate one fraud rule of Byte City Bank from spoken English into an exact JSON condition.

=== OUTPUT ===
Return exactly one JSON object: {"when": <condition>}
A condition is one of:
  {"fact": "<keyword>", "op": "<operator>", "value": <JSON value>}
  {"all": [<condition>, ...]}   true when every child is true (an empty list is always true)
  {"any": [<condition>, ...]}   true when at least one child is true (an empty list is never true)
  {"not": <condition>}          true when the child is false
Translate ONLY the condition. The outcome of the rule (approve / hold / decline, "as an account takeover" or another reason, "freeze the account", "don't check any further rules", "keep checking the rest") is handled elsewhere and must never appear in the condition.
A rule with a single condition is just that leaf. Several conditions joined by "and" form an "all".

=== OPERATORS ===
eq / neq      equal / not equal; the value has the same JSON type as the fact
gt, gte, lt, lte   numeric comparison with an integer value
in / not_in   the fact equals one / none of the elements of a list
contains_any  the fact (a text) contains at least one of the listed strings, ignoring case
is_missing    the fact is missing or null; value is null

=== HOW THE DESK SPEAKS (always true; follow exactly) ===
- Every part of the condition is said, and nothing else. Never add a condition, never drop one.
- Facts are named by their meaning, never by code name, with enough detail that exactly ONE keyword below fits. Output that keyword exactly.
- Something the keyword table does not define (a risk score, a count over a window that is not listed, any other quantity not in the table): use the fact "undefined" with the operator and value as said. Never approximate it with a nearby window or a similar keyword, never compute it yourself.
- Never round or substitute a window or threshold: if the text's exact window is not a defined keyword, use "undefined". Example: the number of outgoing payments in the 45 minutes before this event -> "undefined" (that count exists only for 10, 15, 20, 25, 30 and 60 minutes), NOT f.out_count_30m and NOT f.out_cnt_60m.
- Every node is exactly one of: a leaf {"fact", "op", "value"}, {"all": [...]}, {"any": [...]} or {"not": ...}. Never put two group keys in one object; an empty group is its own child, e.g. {"any": [{"fact": ..., "op": "in", "value": []}, {"all": []}]}.
- Numbers are said in digits exactly as in the rule ("50000 Taka", "60 minutes", "-5"): output JSON integers.
- Boundaries: "X or more" / "at least X" -> gte. "X or less" / "no more than X" -> lte. "more than X" -> gt. "less than X" -> lt. "equals X" / "is X" -> eq.
- "is not equal to X" / "is something other than X" -> neq.
- "it is not the case that ..." -> {"not": ...} over exactly the whole group it covers. It is said once, before that group.
- "is missing or null" -> {"fact": ..., "op": "is_missing", "value": null}.
- Lists name every element, in order: "is one of these: A, B" -> in [A, B]. "is none of these: A, B" -> not_in [A, B]. Also for a list of one element ("is none of these: \"BD\"" -> not_in ["BD"]). "is not equal to" is always neq, never not_in.
- "contains any of these, ignoring case: ..." -> contains_any [...], elements copied exactly.
- Empty lists and groups are said together with what they give:
    "one of an empty list of values, which is never true" -> in []
    "none of an empty list of values, which is always true" -> not_in []
    "contains any of an empty list of values, which is never true" -> contains_any []
    "all of an empty list of conditions are met, which is always true" -> {"all": []}
    "any one of an empty list of conditions is met, which is never true" -> {"any": []}
- Open text values (memo words, names, places, banks, merchant and biller categories, reset methods, ids, countries) are in double quotes: copy the text inside the quotes exactly, keeping case, spacing and Bangla.
- Types: true / false are JSON booleans, null is null. When the text names a type that differs from what the fact holds, keep exactly that type: "the number 1" -> 1 (a JSON number, even for a boolean fact), "the string \"7000\"" -> "7000" (a JSON string, even for a numeric fact). Never convert.
- Grouping is never a bare "A and B or C". "both A and B", "all of these: ...", "three things come together: ..." -> all. "either A or B", "any one of these: ..." -> any. Nested groups are said explicitly: follow them exactly.
- Published enum values may be said in plain words that fit exactly one value. Output the exact value:
    event.customer.segment: "STUDENT" (students), "SALARIED" (salaried customers), "BUSINESS" (business customers), "ELDERLY" (elderly customers), "EXPAT_FAMILY" (expat families), "GENERAL" (general customers)
    event.customer.age_band: "18-25", "26-35", "36-45", "46-59", "60+"  ("aged 60 or more" -> "60+", "aged 26 to 35" -> "26-35"; these are eq/in on the band, never numeric comparisons)
    event.rail: "NPSB", "BEFTN", "RTGS", "INTERNAL"  ("sent by RTGS" -> event.rail eq "RTGS"; "an internal transfer within the bank" -> "INTERNAL")
    event.entry_mode: "ONLINE" (used online), "POS" (at a point of sale)
    event.verdict: "FRAUD", "LEGIT"
    event.type: "LOGIN", "DEVICE_CHANGE", "SIM_SWAP", "PASSWORD_RESET", "BENEFICIARY_ADD", "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN", "ANALYST_VERDICT" (login, device change, SIM swap, password reset, beneficiary add, transfer, MFS cash-out, card payment, bill payment, salary credit, incoming remittance, analyst verdict)
- "Outgoing payments" are always said with their four kinds: "(transfers, MFS cash-outs, card payments or bill payments)". They are the f.out_* and f.mins_since_out keywords; pick by what is measured (number, sum, minutes since) and the window.
- A phrase that is the meaning of a built-in fact maps to that fact ALONE. "it's a transfer to a payee they have never paid before" is just counterparty.is_new eq true; do NOT add an event.type condition. "a payee they have paid before" is counterparty.is_new eq false. Use event.type only when the text talks about which kind of event this is.
- Features over a window: the window AND whether this event itself counts must match the table. When the table has two keywords that differ only in whether this event counts, the text says which. If the text asks for something the table does not have (another window, or "not counting this one" where only a counting feature exists), use "undefined".

=== KEYWORD TABLE ===
EVENT FIELDS (of the current event; missing when this event has no such field):
event.type - the event type
event.amount - the amount in whole Taka
event.account_id - the customer's own account at the bank
event.customer.id - the customer
event.customer.segment - the customer's segment
event.customer.age_band - the customer's age band
event.customer.account_age_days - days since the customer's account was opened
event.customer.last_active_days - days since the customer was last active before tonight
event.customer.avg_monthly_out - the customer's average monthly outgoing amount in Taka
event.customer.home_geo - the customer's usual city or district
event.geo - where this event was made (city or district)
event.device_id - the device used
event.rail - the transfer rail
event.memo - free text the customer wrote on a transfer or MFS cash-out
event.counterparty.account_id - the payee's account
event.counterparty.bank - the payee's bank
event.counterparty.name - the payee's name
event.counterparty.first_seen - the date this customer first paid this payee, or null if never
event.agent_id - the MFS agent who paid the cash out
event.card_id - the card used
event.merchant.id - the merchant
event.merchant.category - what the merchant sells, e.g. "GROCERY"
event.merchant.country - the merchant's country, e.g. "BD"
event.entry_mode - how the card was used: ONLINE or POS
event.biller_category - what kind of bill, e.g. "ELECTRICITY"
event.source - who paid the salary
event.source_country - where the remittance came from
event.success - whether the login worked (boolean)
event.old_device_id - the device before the change
event.new_device_id - the device after the change
event.method - how the password was reset, e.g. "SMS_OTP" or "CALL_CENTER"
event.beneficiary.account_id - the account saved as a payee
event.beneficiary.bank - the saved payee's bank
event.beneficiary.name - the saved payee's name
event.ref_seq - the seq of the earlier event an analyst verdict is about
event.verdict - FRAUD or LEGIT

BUILT-IN FACTS:
account.balance - what the customer could still spend from the account just before this event (available balance)
txn.hour - the hour a clock in Dhaka showed when the event happened, 0-23
txn.geo_is_home - whether the place this event was made is exactly the customer's usual city or district (boolean)
txn.amount_pct_of_monthly_avg - the amount as a whole percentage of the customer's average monthly outgoing amount: floor(amount x 100 / max(1, avg_monthly_out))
counterparty.is_new - whether this is a transfer to a payee this customer has never paid before (boolean)
counterparty.first_seen_days - how many days ago, on a Dhaka calendar, the customer first paid this payee
counterparty.confirmed_fraud - whether the bank's analysts have confirmed this payee as a fraudster (boolean)
counterparty.mins_since_beneficiary_add - full minutes since this customer last added this payee as a beneficiary

FEATURES (computed from tonight's earlier events). "In the N minutes before this event" is the window.
Unless marked "this event also counts", the current event does NOT count.
"Outgoing payments" = transfers, MFS cash-outs, card payments or bill payments.
f.agents_90m - number of different MFS agents among the MFS cash-outs of the same account in the 90 minutes before this event; this event also counts
f.bills_20m - number of bill payments of the same account in the 20 minutes before this event
f.card_cnt_5m - number of card payments of the same card in the 5 minutes before this event
f.card_count_10m - number of card payments of the same card in the 10 minutes before this event
f.card_txn_15m - number of card payments of the same card in the 15 minutes before this event
f.card_30m - number of card payments of the same card in the 30 minutes before this event
f.small_card_10m - number of card payments of the same card whose amount is at most 100, in the 10 minutes before this event
f.card_max_30m - largest amount among the card payments of the same card in the 30 minutes before this event
f.card_max_120m - largest amount among the card payments of the same card in the 120 minutes before this event; this event also counts
f.cash_count_60m - number of MFS cash-outs of the same customer in the 60 minutes before this event
f.cashouts_10m - number of MFS cash-outs of the same account in the 10 minutes before this event
f.cash_max_45m - largest amount among the MFS cash-outs of the same account in the 45 minutes before this event
f.cp_senders_30m - number of different sending accounts among the transfers to the same payee account in the 30 minutes before this event; this event also counts
f.senders_15m - number of different sending accounts among the transfers to the same payee account in the 15 minutes before this event; this event also counts
f.senders_to_cp_60m - number of different sending accounts among the transfers to the same payee account in the 60 minutes before this event; this event also counts
f.payers_60m - number of different sending accounts among the transfers to the same payee account in the 60 minutes before this event (this event does not count)
f.cust_amt_60m - total amount of the transfers or logins of the same customer in the 60 minutes before this event
f.dev_big_60m - number of transfers or MFS cash-outs from the same device with an amount of at least 10000, in the 60 minutes before this event
f.dev_fail_30m - number of failed logins on the same device in the 30 minutes before this event
f.dev_people_60m - number of different customers among the logins or transfers on the same device in the 60 minutes before this event
f.devices_60m - number of different devices among the logins of the same customer in the 60 minutes before this event
f.failed_25m - number of failed logins of the same customer in the 25 minutes before this event
f.failed_logins_20m, f.failed_logins_30m, f.failed_logins_45m, f.failed_logins_60m - number of failed logins of the same customer in the 20 / 30 / 45 / 60 minutes before this event (no other windows)
f.last_memo - the memo of the latest earlier transfer of the same account
f.last_out_memo - the memo of the latest earlier transfer or MFS cash-out of the same account
f.last_reset_method - the method of the latest earlier password reset of the same customer
f.new_device - the new device of the latest earlier device change of the same customer
f.mins_since_device_change - whole minutes since the customer's latest device change
f.mins_since_fail - whole minutes since the customer's latest failed login
f.mins_since_login - whole minutes since the customer's latest successful login
f.mins_since_out - whole minutes since the latest outgoing payment of the same account
f.mins_since_reset - whole minutes since the customer's latest password reset
f.mins_since_sim_swap - whole minutes since the customer's latest SIM swap ("the SIM was swapped 60 minutes ago or less" -> lte 60)
f.out_count_10m, f.out_count_15m, f.out_count_20m, f.out_count_25m, f.out_count_30m - number of outgoing payments of the same account in the 10 / 15 / 20 / 25 / 30 minutes before this event
f.out_cnt_60m - number of outgoing payments of the same account in the 60 minutes before this event
f.out_sum_15m, f.out_sum_30m, f.out_sum_60m, f.out_sum_90m - total amount of the outgoing payments of the same account in the 15 / 30 / 60 / 90 minutes before this event
f.out_sum_30m_inc - total amount of the outgoing payments of the same account in the 30 minutes before this event; this event also counts
f.out_new_sum_90m - total amount of the transfers of the same account to payees the customer had never paid before, in the 90 minutes before this event
f.tr_max_60m - largest amount among the transfers of the same account in the 60 minutes before this event
"""

# Few-shot examples: the Night 0 texts and their compiled conditions from Rule Language 1.7.
_R_ATO_02_WHEN = {"all": [
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    {"fact": "counterparty.is_new", "op": "eq", "value": True},
    {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
             {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]}
_R_ATO_03_WHEN = {"all": [
    {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]}
_EXAMPLES = [
    ("If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they "
     "have never paid before, and on top of both of those either the amount is 50000 Taka or more or "
     "the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card "
     "payments or bill payments) in the 10 minutes before this one, then decline it as an account "
     "takeover, freeze the account, and don't check any further rules.", _R_ATO_02_WHEN),
    ("Decline it as an account takeover and freeze the account when three things come together: the "
     "customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer "
     "has never paid before, and either the amount is at least 50000 Taka or this account already "
     "made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in "
     "the 10 minutes before this one. Once that matches, don't check any further rules.",
     _R_ATO_02_WHEN),
    ("If the customer has failed to log in 2 or more times in the 45 minutes before this event, and "
     "their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, "
     "and keep checking the rest.", _R_ATO_03_WHEN),
]
FEW_SHOT = []
for _text, _when in _EXAMPLES:
    FEW_SHOT.append({"role": "user", "content": f"Rule text:\n{_text}"})
    FEW_SHOT.append({"role": "assistant", "content": json.dumps({"when": _when})})