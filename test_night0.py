"""Play Night 0 through engine.Night directly (no HTTP, no compiler).

Usage:  python test_night0.py [Night_Watch_Night_0.json]

TEST FIXTURE ONLY: the compiled rules below are the ones Rule Language 1.7 shows
for P-03. They are passed to compiler.compile_ruleset_with for this test; the
server never uses them (it compiles with the LLM, see test_compiler.py).
"""
import json
import os
import sys

import compiler
import engine
from replay import compare

R_ATO_02 = {
    "id": "R-ATO-02",
    "when": {"all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                 {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
    "stop": True,
}
R_ATO_03 = {
    "id": "R-ATO-03",
    "when": {"all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
    "stop": False,
}
FIXTURE = {"R-ATO-02": R_ATO_02, "R-ATO-03": R_ATO_03}  # same R-ATO-02 in R-1 and R-2


def compile_fixture(raw_ruleset):
    """Test fixture only: sort/filter with compiler.py, rule bodies from FIXTURE."""
    return compiler.compile_ruleset_with(raw_ruleset, lambda rule_id, text: FIXTURE[rule_id])


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "Night_Watch_Night_0.json")
    with open(path, encoding="utf-8") as f:
        night_file = json.load(f)

    night = engine.Night()
    answered = {}
    failures_total = 0
    # engine.Night expects seq order (main.py's ordering normally ensures this).
    for delivery in sorted(night_file["deliveries"], key=lambda d: d["event"]["seq"]):
        seq = delivery["event"]["seq"]
        if seq not in answered:
            event = delivery["event"]
            compiled = None
            if event["type"] == "SESSION_START":
                compiled = compile_fixture(event["config"]["rules"])
            elif event["type"] == "RULES_UPDATE":
                compiled = compile_fixture(event["rules"])
            answered[seq] = night.process(event, compiled)
        status, body = answered[seq]
        checks, failures = compare(delivery, status, body)
        failures_total += len(failures)
        print(("PASS" if not failures else "FAIL"), f"seq={seq} {delivery['event']['type']}")
        for line in failures:
            print("   ", line)

    # Explicit check of the interesting event.
    status, body = answered[6]
    assert status == 200
    assert body["decision"] == "HOLD", body
    assert body["reason_codes"] == ["ACCOUNT_TAKEOVER"], body
    assert body["matched_rules"] == ["R-ATO-03"], body
    assert body["actions"] == [], body
    assert body["balance_after"] == 65000, body
    assert body["facts"] == {"f.mins_since_sim_swap": 15, "counterparty.is_new": True,
                             "f.out_count_10m": 0, "f.failed_logins_45m": 2}, body
    assert type(body["facts"]["f.out_count_10m"]) is int  # not a bool
    print("\nseq 6:", body["explanation"])
    print("ALL PASS" if failures_total == 0 else f"{failures_total} FAILURES")
    sys.exit(1 if failures_total else 0)


if __name__ == "__main__":
    main()