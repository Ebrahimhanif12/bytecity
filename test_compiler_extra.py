"""Hidden-rule stress test: 20 NEW rule texts in Rule Language 1.7 style.

Usage:  python test_compiler_extra.py            (needs OPENAI_API_KEY, OPENAI_MODEL=gpt-4.1)
        python test_compiler_extra.py --offline  (outcome regex + window-check sanity only)

Expected trees are hand-derived from the keyword table. The offline part also checks
that every expected tree survives compiler.check_windows (the text names each window).
"""
import asyncio
import json
import os
import sys

import compiler
from test_compiler import normalize, run_llm


def leaf(fact, op, value):
    return {"fact": fact, "op": op, "value": value}


T, F = True, False
CASES = [
    ("01 f.cash_count_60m + segment ELDERLY",
     "If the customer is an elderly customer and this customer has made 3 or more MFS cash-outs in "
     "the 60 minutes before this event, hold it for the analysts as a social engineering scam, and "
     "keep checking the rest.",
     {"all": [leaf("event.customer.segment", "eq", "ELDERLY"), leaf("f.cash_count_60m", "gte", 3)]},
     ("HOLD", "SOCIAL_ENGINEERING_SCAM", F, F)),
    ("02 f.agents_90m (this one counts)",
     "Decline it as mule activity and don't check any further rules when the number of different "
     "MFS agents across this account's MFS cash-outs in the 90 minutes before this event, this one "
     "included, is 3 or more.",
     leaf("f.agents_90m", "gte", 3),
     ("DECLINE", "MULE_ACTIVITY", F, T)),
    ("03 f.cashouts_10m + amount, freeze",
     "If the account has made more than 2 MFS cash-outs in the 10 minutes before this one and the "
     "amount is at least 20000 Taka, decline it as mule activity, freeze the account, and don't "
     "check any further rules.",
     {"all": [leaf("f.cashouts_10m", "gt", 2), leaf("event.amount", "gte", 20000)]},
     ("DECLINE", "MULE_ACTIVITY", T, T)),
    ("04 f.card_cnt_5m, decline + keep checking",
     "If the same card was used for 3 or more card payments in the 5 minutes before this one, "
     "decline it as card testing and keep checking the rest.",
     leaf("f.card_cnt_5m", "gte", 3),
     ("DECLINE", "CARD_TESTING", F, F)),
    ("05 f.card_count_10m + entry mode ONLINE, outcome first",
     "Hold it for the analysts as card testing, and keep checking the rest, when both the card was "
     "used online and the number of card payments with the same card in the 10 minutes before this "
     "event is 4 or more.",
     {"all": [leaf("event.entry_mode", "eq", "ONLINE"), leaf("f.card_count_10m", "gte", 4)]},
     ("HOLD", "CARD_TESTING", F, F)),
    ("06 f.card_txn_15m + merchant country none of BD",
     "If the merchant's country is none of these: \"BD\", and the same card made at least 5 card "
     "payments in the 15 minutes before this event, decline it as card testing and don't check any "
     "further rules.",
     {"all": [leaf("event.merchant.country", "not_in", ["BD"]), leaf("f.card_txn_15m", "gte", 5)]},
     ("DECLINE", "CARD_TESTING", F, T)),
    ("07 f.small_card_10m + f.card_max_30m",
     "Decline it as card testing and don't check any further rules when two things come together: "
     "the same card made 2 or more card payments of no more than 100 Taka each in the 10 minutes "
     "before this one, and the largest card payment of the same card in the 30 minutes before this "
     "one is 100 Taka or less.",
     {"all": [leaf("f.small_card_10m", "gte", 2), leaf("f.card_max_30m", "lte", 100)]},
     ("DECLINE", "CARD_TESTING", F, T)),
    ("08 f.senders_15m (counting this one)",
     "If the number of different accounts that sent transfers to this same payee in the 15 minutes "
     "before this event, counting this one, is 4 or more, hold it for the analysts as mule activity "
     "and keep checking the rest.",
     leaf("f.senders_15m", "gte", 4),
     ("HOLD", "MULE_ACTIVITY", F, F)),
    ("09 f.payers_60m (not counting this one), freeze",
     "If the number of different accounts that sent transfers to this same payee in the 60 minutes "
     "before this event, not counting this one, is 5 or more, decline it as mule activity, freeze "
     "the account, and don't check any further rules.",
     leaf("f.payers_60m", "gte", 5),
     ("DECLINE", "MULE_ACTIVITY", T, T)),
    ("10 f.senders_to_cp_60m (this one included), outcome first",
     "Hold it for the analysts as mule activity and keep checking the rest when the number of "
     "different accounts that sent transfers to this same payee in the 60 minutes before this "
     "event, this one included, is at least 6.",
     leaf("f.senders_to_cp_60m", "gte", 6),
     ("HOLD", "MULE_ACTIVITY", F, F)),
    ("11 f.out_sum_30m_inc vs f.out_sum_30m",
     "If the total amount of this account's outgoing payments (transfers, MFS cash-outs, card "
     "payments or bill payments) in the 30 minutes before this event, including this one, is "
     "100000 Taka or more, and the total amount of this account's outgoing payments (transfers, MFS "
     "cash-outs, card payments or bill payments) in the 30 minutes before this event, not counting "
     "this one, is less than 10000 Taka, hold it for the analysts as an account takeover and keep "
     "checking the rest.",
     {"all": [leaf("f.out_sum_30m_inc", "gte", 100000), leaf("f.out_sum_30m", "lt", 10000)]},
     ("HOLD", "ACCOUNT_TAKEOVER", F, F)),
    ("12 f.out_new_sum_90m, outcome first",
     "Decline it as a social engineering scam and don't check any further rules when the total "
     "amount this account sent by transfer to payees the customer had never paid before, in the 90 "
     "minutes before this event, is more than 150000 Taka.",
     leaf("f.out_new_sum_90m", "gt", 150000),
     ("DECLINE", "SOCIAL_ENGINEERING_SCAM", F, T)),
    ("13 either f.dev_people_60m or f.devices_60m",
     "If either the number of different customers who logged in or made transfers on this same "
     "device in the 60 minutes before this event is 3 or more, or the number of different devices "
     "this customer logged in from in the 60 minutes before this event is 3 or more, hold it for "
     "the analysts as an account takeover and keep checking the rest.",
     {"any": [leaf("f.dev_people_60m", "gte", 3), leaf("f.devices_60m", "gte", 3)]},
     ("HOLD", "ACCOUNT_TAKEOVER", F, F)),
    ("14 device change + reset + last reset method \"CALL_CENTER\"",
     "Decline it as an account takeover, freeze the account, and don't check any further rules, "
     "when three things come together: the customer's latest device change was 30 minutes ago or "
     "less, their latest password reset was 30 minutes ago or less, and the method of that latest "
     "password reset is \"CALL_CENTER\".",
     {"all": [leaf("f.mins_since_device_change", "lte", 30), leaf("f.mins_since_reset", "lte", 30),
              leaf("f.last_reset_method", "eq", "CALL_CENTER")]},
     ("DECLINE", "ACCOUNT_TAKEOVER", T, T)),
    ("15 f.last_memo contains_any Bangla/Banglish",
     "If the memo on this account's latest earlier transfer contains any of these, ignoring case: "
     "\"taka dao\", \"বিকাশ\", \"urgent\", hold it for the analysts as a social engineering scam, "
     "and keep checking the rest.",
     leaf("f.last_memo", "contains_any", ["taka dao", "বিকাশ", "urgent"]),
     ("HOLD", "SOCIAL_ENGINEERING_SCAM", F, F)),
    ("16 counterparty.mins_since_beneficiary_add",
     "Decline it as a social engineering scam and don't check any further rules when both the full "
     "minutes since this customer last added this payee as a beneficiary are 10 or less, and the "
     "amount is 50000 Taka or more.",
     {"all": [leaf("counterparty.mins_since_beneficiary_add", "lte", 10),
              leaf("event.amount", "gte", 50000)]},
     ("DECLINE", "SOCIAL_ENGINEERING_SCAM", F, T)),
    ("17 either confirmed_fraud true or first_seen_days",
     "If either whether the bank's analysts have confirmed this payee as a fraudster is true, or "
     "the customer first paid this payee less than 2 days ago, hold it for the analysts as mule "
     "activity and keep checking the rest.",
     {"any": [leaf("counterparty.confirmed_fraud", "eq", True),
              leaf("counterparty.first_seen_days", "lt", 2)]},
     ("HOLD", "MULE_ACTIVITY", F, F)),
    ("18 txn.hour + geo_is_home false + amount pct",
     "Hold it for the analysts as an account takeover, and keep checking the rest, when all of "
     "these are true: the hour a clock in Dhaka showed when it happened is at least 1; that hour is "
     "less than 5; whether it was made in the customer's usual city or district is false; and the "
     "amount as a whole percentage of the customer's average monthly outgoing amount is 300 or more.",
     {"all": [leaf("txn.hour", "gte", 1), leaf("txn.hour", "lt", 5),
              leaf("txn.geo_is_home", "eq", False), leaf("txn.amount_pct_of_monthly_avg", "gte", 300)]},
     ("HOLD", "ACCOUNT_TAKEOVER", F, F)),
    ("19 dormant: last_active_days + account.balance",
     "Decline it as a dormant reactivation and don't check any further rules when the customer was "
     "last active 365 days or more before tonight and what the customer could still spend from the "
     "account just before this event is 20000 Taka or more.",
     {"all": [leaf("event.customer.last_active_days", "gte", 365),
              leaf("account.balance", "gte", 20000)]},
     ("DECLINE", "DORMANT_REACTIVATION", F, T)),
    ("20 not over a group: age 60+ / RTGS, no fraud reason",
     "Approve it with no fraud reason and don't check any further rules when it is not the case "
     "that any one of these is true: the customer is aged 60 or more, the payment was sent by RTGS.",
     {"not": {"any": [leaf("event.customer.age_band", "eq", "60+"), leaf("event.rail", "eq", "RTGS")]}},
     ("APPROVE", "NONE", F, T)),
]


def run_offline() -> int:
    failed = 0
    print("== outcome regex + window check (offline) ==")
    for name, text, when, outcome in CASES:
        problems = []
        try:
            got = compiler.finish_outcome(compiler.parse_outcome(text), {})
        except compiler.LlmError as e:
            got = f"regex incomplete: {e}"
        if got != outcome:
            problems.append(f"outcome {got} != {outcome}")
        cleaned = compiler.check_windows(compiler.clean_condition(when), text)
        if normalize(cleaned) != normalize(when):
            problems.append(f"expected tree does not survive validation: {json.dumps(cleaned)}")
        failed += bool(problems)
        print(("PASS" if not problems else "FAIL"), name, "; ".join(problems))
    return failed


def main():
    failed = run_offline()
    if "--offline" not in sys.argv:
        if not os.environ.get("OPENAI_API_KEY"):
            print("\nOPENAI_API_KEY not set: skipping the LLM part")
            failed += 1
        else:
            failed += asyncio.run(run_llm(CASES))
    print("\nALL PASS" if failed == 0 else f"\n{failed} FAILED")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
