"""Tests for compiler.py.

Usage:
  python test_compiler.py [Night_Watch_Night_0.json] [--offline]

  --offline  only the outcome-regex and validation tests (no API key needed)
  otherwise  also (a) Night 0 rule texts and (b) 16 synthetic texts through the real
             OpenAI API (needs OPENAI_API_KEY and OPENAI_MODEL)

(c) End-to-end: start the server and replay Night 0, expecting 40/40:
  uvicorn main:app --port 8000
  python replay.py http://localhost:8000 Night_Watch_Night_0.json
"""
import asyncio
import json
import os
import sys
import time

import compiler
from test_night0 import FIXTURE

# (text, expected condition, expected outcome (decision, reason, freeze, stop))
CASES = [
    ("not over a group",
     "Hold it for the analysts as mule activity, and keep checking the rest, when it is not the case "
     "that both the payee's bank is \"Eastern Bank\" and the amount is 10000 Taka or more.",
     {"not": {"all": [{"fact": "event.counterparty.bank", "op": "eq", "value": "Eastern Bank"},
                      {"fact": "event.amount", "op": "gte", "value": 10000}]}},
     ("HOLD", "MULE_ACTIVITY", False, False)),
    ("is_missing",
     "If the memo the customer wrote is missing or null, and the amount is more than 20000 Taka, "
     "decline it as a social engineering scam and don't check any further rules.",
     {"all": [{"fact": "event.memo", "op": "is_missing", "value": None},
              {"fact": "event.amount", "op": "gt", "value": 20000}]},
     ("DECLINE", "SOCIAL_ENGINEERING_SCAM", False, True)),
    ("in list of enum plain words",
     "If the customer's segment is one of these: students, elderly customers, hold it for the "
     "analysts as mule activity and keep checking the rest.",
     {"fact": "event.customer.segment", "op": "in", "value": ["STUDENT", "ELDERLY"]},
     ("HOLD", "MULE_ACTIVITY", False, False)),
    ("not_in one-element list",
     "Decline it as card testing when both the merchant's country is none of these: \"BD\", and the "
     "card was used online. Don't check any further rules.",
     {"all": [{"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
              {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}]},
     ("DECLINE", "CARD_TESTING", False, True)),
    ("contains_any with Bangla",
     "If the memo contains any of these, ignoring case: \"invest\", \"bonus\", \"লাভ\", hold it for "
     "the analysts as a social engineering scam, and keep checking the rest.",
     {"fact": "event.memo", "op": "contains_any", "value": ["invest", "bonus", "লাভ"]},
     ("HOLD", "SOCIAL_ENGINEERING_SCAM", False, False)),
    ("typed value: the number 1",
     "If whether this is a transfer to a payee the customer has never paid before equals the number "
     "1, decline it as an account takeover and don't check any further rules.",
     {"fact": "counterparty.is_new", "op": "eq", "value": 1},
     ("DECLINE", "ACCOUNT_TAKEOVER", False, True)),
    ("typed value: the string \"7000\"",
     "Approve it with no fraud reason and keep checking the rest if the amount equals the string "
     "\"7000\".",
     {"fact": "event.amount", "op": "eq", "value": "7000"},
     ("APPROVE", "NONE", False, False)),
    ("enum plain words: age band and rail",
     "If the customer is aged 60 or more and the payment was sent by RTGS, hold it for the analysts "
     "as a social engineering scam and keep checking the rest.",
     {"all": [{"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
              {"fact": "event.rail", "op": "eq", "value": "RTGS"}]},
     ("HOLD", "SOCIAL_ENGINEERING_SCAM", False, False)),
    ("either/or nested inside all, freeze, stop said last",
     "Decline it as mule activity and freeze the account when three things come together: the "
     "number of different accounts that sent transfers to this same payee in the 15 minutes before "
     "this event, this one included, is 3 or more; the payee is someone this customer has never "
     "paid before; and either the amount is at least 30000 Taka or the customer's account was "
     "opened less than 30 days ago. Don't check any further rules.",
     {"all": [{"fact": "f.senders_15m", "op": "gte", "value": 3},
              {"fact": "counterparty.is_new", "op": "eq", "value": True},
              {"any": [{"fact": "event.amount", "op": "gte", "value": 30000},
                       {"fact": "event.customer.account_age_days", "op": "lt", "value": 30}]}]},
     ("DECLINE", "MULE_ACTIVITY", True, True)),
    ("outcome first",
     "Hold it for the analysts as a dormant reactivation, and keep checking the rest, when the "
     "customer was last active more than 180 days before tonight and the amount as a whole "
     "percentage of their average monthly outgoing amount is 200 or more.",
     {"all": [{"fact": "event.customer.last_active_days", "op": "gt", "value": 180},
              {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 200}]},
     ("HOLD", "DORMANT_REACTIVATION", False, False)),
    ("freeze, outcome last",
     "If the account has made 3 or more MFS cash-outs in the 10 minutes before this event, decline "
     "it as mule activity, freeze the account, and don't check any further rules.",
     {"fact": "f.cashouts_10m", "op": "gte", "value": 3},
     ("DECLINE", "MULE_ACTIVITY", True, True)),
    ("stop false, boolean false, neq",
     "If whether this payment was made in the customer's usual city or district is false, and the "
     "place where it was made is something other than \"Dhaka\", hold it for the analysts as an "
     "account takeover and keep checking the rest.",
     {"all": [{"fact": "txn.geo_is_home", "op": "eq", "value": False},
              {"fact": "event.geo", "op": "neq", "value": "Dhaka"}]},
     ("HOLD", "ACCOUNT_TAKEOVER", False, False)),
    ("undefined concept",
     "If the customer's risk score is more than 80, decline it as an account takeover and don't "
     "check any further rules.",
     {"fact": "undefined", "op": "gt", "value": 80},
     ("DECLINE", "ACCOUNT_TAKEOVER", False, True)),
    ("undefined window",
     "If the customer has failed to log in 1 or more times in the 15 minutes before this event, "
     "hold it for the analysts as an account takeover and keep checking the rest.",
     {"fact": "undefined", "op": "gte", "value": 1},
     ("HOLD", "ACCOUNT_TAKEOVER", False, False)),
    ("empty list and empty group",
     "Approve it with no fraud reason, and keep checking the rest, when either the rail is one of an "
     "empty list of values, which is never true, or all of an empty list of conditions are met, "
     "which is always true.",
     {"any": [{"fact": "event.rail", "op": "in", "value": []}, {"all": []}]},
     ("APPROVE", "NONE", False, False)),
    ("quoted outcome word is data; include-current sum",
     "If the memo of the latest earlier transfer from this account is \"please hold\", and the total "
     "amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from "
     "this account in the 30 minutes before this event, this one included, is 100000 Taka or more, "
     "decline it as a social engineering scam and don't check any further rules.",
     {"all": [{"fact": "f.last_memo", "op": "eq", "value": "please hold"},
              {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 100000}]},
     ("DECLINE", "SOCIAL_ENGINEERING_SCAM", False, True)),
]


def normalize(cond):
    """Canonical form for comparison: all/any children sorted, single-child groups unwrapped."""
    if "all" in cond or "any" in cond:
        kind = "all" if "all" in cond else "any"
        children = [normalize(c) for c in cond[kind]]
        if len(children) == 1:
            return children[0]
        return {kind: sorted(children, key=lambda c: json.dumps(c, sort_keys=True))}
    if "not" in cond:
        return {"not": normalize(cond["not"])}
    return {"fact": cond["fact"], "op": cond["op"], "value": cond.get("value")}


def same(a, b) -> bool:
    return json.dumps(normalize(a), sort_keys=True) == json.dumps(normalize(b), sort_keys=True)


def night0_cases(path):
    """(name, text, expected when, expected outcome) for every rule text in Night 0."""
    with open(path, encoding="utf-8") as f:
        night = json.load(f)
    cases = []
    for d in night["deliveries"]:
        e = d["event"]
        ruleset = (e.get("config") or {}).get("rules") if e["type"] == "SESSION_START" else e.get("rules")
        if e["type"] not in ("SESSION_START", "RULES_UPDATE") or not ruleset:
            continue
        for r in ruleset["rules"]:
            fx = FIXTURE[r["id"]]
            outcome = (fx["then"]["decision"], fx["then"]["reason"], fx["then"]["freeze"], fx["stop"])
            cases.append((f"Night 0 {ruleset['version']} {r['id']}", r["text"], fx["when"], outcome))
    return cases


# -----------------------------------------------------------------------------
# Offline: outcome regex + validation
# -----------------------------------------------------------------------------

def run_offline(cases) -> int:
    failed = 0
    print("== outcome regex (offline) ==")
    for name, text, _, outcome in cases:
        parsed = compiler.parse_outcome(text)
        try:
            got = compiler.finish_outcome(parsed, {})
        except compiler.LlmError as e:
            got = f"regex incomplete: {e}"
        ok = got == outcome
        failed += not ok
        print(("PASS" if ok else "FAIL"), name, "" if ok else f"-> got {got}, expected {outcome}")

    print("\n== condition validation (offline) ==")
    checks = [
        ("unknown fact -> undefined",
         compiler.clean_condition({"fact": "risk.score", "op": "gt", "value": 1}),
         {"fact": "undefined", "op": "gt", "value": 1}),
        ("single-child all unwrapped",
         compiler.clean_condition({"all": [{"fact": "event.amount", "op": "gt", "value": 1}]}),
         {"fact": "event.amount", "op": "gt", "value": 1}),
        ("empty all kept", compiler.clean_condition({"all": []}), {"all": []}),
        ("is_missing without value",
         compiler.clean_condition({"fact": "event.memo", "op": "is_missing"}),
         {"fact": "event.memo", "op": "is_missing", "value": None}),
    ]
    for name, got, expected in checks:
        ok = got == expected
        failed += not ok
        print(("PASS" if ok else "FAIL"), name, "" if ok else f"-> {got}")
    print("\n== window check (offline) ==")
    leaf = lambda f: {"fact": f, "op": "gte", "value": 1}
    window_cases = [
        ("15-minute text, model said 20m -> undefined",
         "If the customer has failed to log in 1 or more times in the 15 minutes before this event, hold it",
         leaf("f.failed_logins_20m"), leaf("undefined")),
        ("window named -> kept",
         "sent 1 or more outgoing payments (...) in the 10 minutes before this one",
         leaf("f.out_count_10m"), leaf("f.out_count_10m")),
        ("'N minutes ago' is not a window -> undefined",
         "failed logins in the 15 minutes before this event, and the SIM was swapped 20 minutes ago or less",
         leaf("f.failed_logins_20m"), leaf("undefined")),
        ("130 minutes does not name a 30-minute window",
         "the number of card payments in the 130 minutes before this event", leaf("f.card_30m"),
         leaf("undefined")),
        ("_inc keyword, singular/hyphen form",
         "the total in the 30-minute window before this event, this one included",
         leaf("f.out_sum_30m_inc"), leaf("f.out_sum_30m_inc")),
        ("number inside quotes does not count",
         "the memo is \"45 minutes\" and failed logins are 2 or more", leaf("f.failed_logins_45m"),
         leaf("undefined")),
        ("features without a window untouched",
         "the latest SIM swap was 60 minutes ago or less", leaf("f.mins_since_sim_swap"),
         leaf("f.mins_since_sim_swap")),
        ("nested groups",
         "in the 10 minutes before this event",
         {"all": [{"not": leaf("f.out_sum_15m")}, {"any": [leaf("f.out_count_10m"), {"all": []}]}]},
         {"all": [{"not": leaf("undefined")}, {"any": [leaf("f.out_count_10m"), {"all": []}]}]}),
    ]
    for name, text, cond, expected in window_cases:
        got = compiler.check_windows(cond, text)
        ok = got == expected
        failed += not ok
        print(("PASS" if ok else "FAIL"), name, "" if ok else f"-> {got}")

    print("\n== invalid nodes are rejected (offline) ==")
    for name, bad in [("two group keys {any: [], all: []}", {"any": [], "all": []}),
                      ("unknown op", {"fact": "event.amount", "op": "between", "value": 1}),
                      ("in without list", {"fact": "event.rail", "op": "in", "value": "RTGS"}),
                      ("too deep", {"not": {"not": {"not": {"not": {"not": {"not": {
                          "fact": "event.amount", "op": "gt", "value": 1}}}}}}})]:
        try:
            compiler.clean_condition(bad)
            ok = False
        except compiler.CompileError:
            ok = True
        failed += not ok
        print(("PASS" if ok else "FAIL"), "rejects", name)
    return failed


# -----------------------------------------------------------------------------
# With the API: (a) Night 0 and (b) synthetic texts
# -----------------------------------------------------------------------------

async def run_llm(cases) -> int:
    failed = 0
    print(f"\n== LLM compile (model {os.environ.get('OPENAI_MODEL') or compiler.DEFAULT_MODEL}) ==")
    loop = asyncio.get_running_loop()
    for name, text, expected_when, outcome in cases:
        started = time.monotonic()
        try:
            body = await compiler.compile_text(text, loop.time() + compiler.COMPILE_DEADLINE_S)
        except compiler.CompileError as e:
            failed += 1
            print(f"FAIL {name}: CompileError {e}")
            continue
        seconds = time.monotonic() - started
        got_outcome = (body["then"]["decision"], body["then"]["reason"], body["then"]["freeze"],
                       body["stop"])
        problems = []
        if not same(body["when"], expected_when):
            problems.append(f"when:\n      got      {json.dumps(normalize(body['when']), ensure_ascii=False)}"
                            f"\n      expected {json.dumps(normalize(expected_when), ensure_ascii=False)}")
        if got_outcome != outcome:
            problems.append(f"outcome: got {got_outcome}, expected {outcome}")
        failed += bool(problems)
        print(("PASS" if not problems else "FAIL"), f"{name} ({seconds:.1f}s)")
        for p in problems:
            print("    ", p)
    return failed


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    offline = "--offline" in sys.argv
    here = os.path.dirname(os.path.abspath(__file__))
    night_path = args[0] if args else os.path.join(here, "Night_Watch_Night_0.json")
    cases = night0_cases(night_path) + [(n, t, w, o) for n, t, w, o in CASES]

    failed = run_offline(cases)
    if not offline:
        if not os.environ.get("OPENAI_API_KEY"):
            print("\nOPENAI_API_KEY not set: skipping the LLM tests (use --offline to silence)")
            failed += 1
        else:
            failed += asyncio.run(run_llm(cases))
    print("\nALL PASS" if failed == 0 else f"\n{failed} FAILED")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()