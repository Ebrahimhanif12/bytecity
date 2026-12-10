"""Unit tests for rules.py (operators, conditions, evaluation) and features.py (facts/features).

Usage:  python test_rules_features.py        (or: pytest test_rules_features.py)
"""
import sys
from datetime import datetime, timedelta, timezone

import compiler
import engine
import features
import rules
from rules import leaf, matches

DHAKA = timezone(timedelta(hours=6))
T0 = datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA)
CUSTOMERS = {"C-1": "Rajshahi", "C-2": "Dhaka"}
_absent = object()


def at(minutes=0, seconds=0) -> str:
    return (T0 + timedelta(minutes=minutes, seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S+06:00")


def cust(cid="C-1", avg=30000):
    return {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
            "last_active_days": 1, "avg_monthly_out": avg, "home_geo": CUSTOMERS.get(cid, "Dhaka")}


_seq = [100]


def ev(kind, t, **fields):
    _seq[0] += 1
    e = {"session_id": "T", "seq": _seq[0], "type": kind, "ts": t, "received_at": t}
    e.update(fields)
    return e


def transfer(t, amount=1000, account="A-1", cp="X-1", first_seen=None, device="D-1",
             customer="C-1", geo="Dhaka", memo=_absent, rail="NPSB"):
    e = ev("TRANSFER", t, customer=cust(customer), account_id=account, amount=amount, rail=rail,
           device_id=device, geo=geo,
           counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen})
    if memo is not _absent:
        e["memo"] = memo
    return e


def cashout(t, amount=1000, agent="AG-1", account="A-1", customer="C-1", memo=_absent):
    e = ev("MFS_CASHOUT", t, customer=cust(customer), account_id=account, amount=amount,
           agent_id=agent, geo="Dhaka")
    if memo is not _absent:
        e["memo"] = memo
    return e


def card(t, amount=500, card_id="K-1", account="A-1"):
    return ev("CARD_TXN", t, customer=cust(), account_id=account, amount=amount, card_id=card_id,
              merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="POS")


def bill(t, amount=500, account="A-1"):
    return ev("BILL_PAY", t, customer=cust(), account_id=account, amount=amount,
              biller_category="ELECTRICITY")


def login(t, success, device="D-1", customer="C-1"):
    return ev("LOGIN", t, customer=cust(customer), device_id=device, geo="Dhaka", success=success)


def new_night(history=()):
    night = engine.Night()
    empty = {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
    night.process({"session_id": "T", "seq": 1, "type": "SESSION_START", "ts": at(-600),
                   "received_at": at(-600), "config": {
                       "night_start": at(-600), "night_end": at(600), "hold_capacity_per_hour": 5,
                       "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 50000},
                                    {"account_id": "A-2", "customer_id": "C-2", "balance": 50000},
                                    {"account_id": "A-3", "customer_id": "C-3", "balance": 50000}],
                       "rules": empty}}, compiler.compile_ruleset_with(empty, None))
    night.history.extend(history)
    return night


def fact(name, current, history=()):
    return features.get_fact(name, current, new_night(history))


# Rule Language 1.4: strict types

def test_strict_type_traps():
    assert leaf(True, "eq", 1) is False          # Python: True == 1
    assert leaf(1, "eq", True) is False
    assert leaf(True, "neq", 1) is False         # different type -> false, even for neq
    assert leaf(True, "in", [1]) is False        # Python: True in [1]
    assert leaf(1, "in", [True]) is False
    assert leaf(True, "not_in", [1]) is True     # different type never equals
    assert leaf(0, "eq", False) is False
    assert leaf(True, "gt", 0) is False          # booleans are not numbers
    assert leaf(5, "gte", True) is False
    assert leaf("7000", "eq", 7000) is False
    assert leaf(7000, "eq", 7000) is True
    assert leaf(5, "neq", 6) is True
    assert leaf("a", "neq", "A") is True         # case-sensitive
    assert leaf("a ", "eq", "a") is False        # no trimming
    assert leaf(10 ** 20, "gt", 2 ** 40) is True  # beyond 32/64 bits


def test_missing_and_null():
    for op, value in [("eq", 1), ("neq", 1), ("in", [1]), ("not_in", [1]), ("gt", 0),
                      ("lte", 0), ("contains_any", [""])]:
        assert leaf(None, op, value) is False, op
    assert leaf(None, "is_missing", None) is True
    assert leaf(0, "is_missing", None) is False
    assert leaf("", "is_missing", None) is False   # "" is present
    lookup = {}.get
    assert matches({"not": {"fact": "f.nope", "op": "neq", "value": 1}}, lookup) is True


def test_in_and_contains_any():
    assert leaf("x", "in", []) is False
    assert leaf("x", "not_in", []) is True
    assert leaf("RTGS", "in", ["NPSB", "RTGS"]) is True
    assert leaf("Café BAR", "contains_any", ["café"]) is True   # NFC + lower-case
    assert leaf("Invest BONUS", "contains_any", ["bonus"]) is True
    assert leaf("anything", "contains_any", [""]) is True               # "" matches present
    assert leaf("anything", "contains_any", []) is False
    assert leaf(123, "contains_any", ["1"]) is False                    # fact must be a string
    assert leaf("abc", "contains_any", [1, "zz"]) is False
    assert leaf("abc", "unknown_op", 1) is False


def test_conditions():
    lookup = {"a": 1}.get
    assert matches({"all": []}, lookup) is True
    assert matches({"any": []}, lookup) is False
    assert matches({"not": {"all": []}}, lookup) is False
    assert matches({"any": [{"fact": "a", "op": "eq", "value": 2},
                            {"fact": "a", "op": "eq", "value": 1}]}, lookup) is True


# Event fields, built-ins

def test_event_fields():
    t = transfer(at(0), memo=None)
    assert features.get_fact("event.amount", t, None) == 1000
    assert features.get_fact("event.customer.segment", t, None) == "SALARIED"
    assert features.get_fact("event.memo", t, None) is None            # null -> missing
    assert features.get_fact("event.counterparty.first_seen", t, None) is None
    assert features.get_fact("event.merchant.category", t, None) is None  # not on TRANSFER
    assert features.get_fact("event.session_id", t, None) is None      # not a keyword
    assert features.get_fact("risk.score", t, None) is None            # unknown -> missing


def test_builtins():
    night = new_night()
    t = transfer(at(80), amount=15000, geo="Rajshahi")    # 23:20 Dhaka
    assert features.get_fact("account.balance", t, night) == 50000
    assert features.get_fact("txn.hour", t, night) == 23
    assert features.get_fact("txn.geo_is_home", t, night) is True
    assert features.get_fact("txn.geo_is_home", transfer(at(0), geo="Dhaka"), night) is False
    assert features.get_fact("txn.geo_is_home", cashout(at(0)), night) is False
    assert features.get_fact("txn.geo_is_home", card(at(0)), night) is None   # no geo
    assert features.get_fact("txn.geo_is_home", bill(at(0)), night) is None
    assert features.get_fact("txn.amount_pct_of_monthly_avg", t, night) == 50  # 15000*100/30000
    odd = transfer(at(0), amount=1)
    odd["customer"] = cust(avg=3)
    assert features.get_fact("txn.amount_pct_of_monthly_avg", odd, night) == 33  # floor
    odd["customer"] = cust(avg=0)
    assert features.get_fact("txn.amount_pct_of_monthly_avg", odd, night) == 100  # max(1, 0)
    assert features.get_fact("counterparty.is_new", t, night) is True
    assert features.get_fact("counterparty.first_seen_days", t, night) is None
    assert features.get_fact("counterparty.confirmed_fraud", t, night) is False
    assert features.get_fact("counterparty.mins_since_beneficiary_add", t, night) is None
    # TRANSFER-only facts are missing on other events
    for name in ("counterparty.is_new", "counterparty.confirmed_fraud",
                 "counterparty.first_seen_days", "counterparty.mins_since_beneficiary_add"):
        assert features.get_fact(name, card(at(0)), night) is None, name
    # first_seen_days counts calendar days in Dhaka: 00:30 on the 11th vs first_seen the 10th
    late = transfer(at(150), first_seen="2026-12-10")      # 2026-12-11T00:30+06:00
    assert features.get_fact("counterparty.first_seen_days", late, night) == 1
    assert features.get_fact("counterparty.is_new", late, night) is False
    old = transfer(at(0), first_seen="2026-11-30")
    assert features.get_fact("counterparty.first_seen_days", old, night) == 10


def test_beneficiary_add_and_confirmed_fraud():
    def add(t, payee, customer="C-1"):
        return ev("BENEFICIARY_ADD", t, customer=cust(customer),
                  beneficiary={"account_id": payee, "bank": "B", "name": "N"})
    history = [add(at(0), "X-1"), add(at(10), "X-1", customer="C-2"), add(at(5), "X-9")]
    current = transfer(at(12, 59), cp="X-1")
    # Same customer and same payee: the add at 0 (C-2's add at 10 does not count).
    assert fact("counterparty.mins_since_beneficiary_add", current, history) == 12
    # FRAUD verdict on a transfer marks its payee, whatever the decision was.
    night = new_night()
    first = transfer(at(0), cp="X-7")
    night.process(first)
    night.process(ev("ANALYST_VERDICT", at(1), ref_seq=first["seq"], verdict="FRAUD"))
    assert features.get_fact("counterparty.confirmed_fraud", transfer(at(2), cp="X-7"), night) is True
    assert features.get_fact("counterparty.confirmed_fraud", transfer(at(2), cp="X-8"), night) is False


# Features: windows, include-current, missing keys, distinct counts, families

def test_window_boundaries():
    now = at(30)
    exactly = transfer(at(20))           # t - 10 min exactly: included
    just_out = transfer(at(19, 59))      # t - 10 min - 1 s: excluded
    assert fact("f.out_count_10m", transfer(now), [exactly]) == 1
    assert fact("f.out_count_10m", transfer(now), [just_out]) == 0
    assert fact("f.out_count_10m", transfer(now), [transfer(now)]) == 1   # same second: included
    assert fact("f.out_count_15m", transfer(now), [just_out, exactly]) == 2


def test_include_current_only_where_the_table_says():
    history = [transfer(at(0), account="A-2", cp="X-5"), transfer(at(1), account="A-2", cp="X-5")]
    current = transfer(at(5), account="A-1", cp="X-5")
    assert fact("f.senders_15m", current, history) == 2        # A-2 + current A-1
    assert fact("f.cp_senders_30m", current, history) == 2
    assert fact("f.senders_to_cp_60m", current, history) == 2
    assert fact("f.payers_60m", current, history) == 1         # current excluded
    out = [transfer(at(0), amount=100), cashout(at(1), amount=200)]
    current = transfer(at(5), amount=1000)
    assert fact("f.out_sum_30m_inc", current, out) == 1300
    assert fact("f.out_sum_30m", current, out) == 300
    cards = [card(at(0), amount=300)]
    assert fact("f.card_max_120m", card(at(5), amount=900), cards) == 900   # current counts
    assert fact("f.card_max_30m", card(at(5), amount=900), cards) == 300    # current excluded
    assert fact("f.card_max_120m", card(at(5), amount=100), []) == 100
    assert fact("f.card_max_30m", card(at(5), amount=100), []) is None
    # agents_90m: current counts only if it is an MFS cash-out
    cash = [cashout(at(0), agent="AG-1")]
    assert fact("f.agents_90m", cashout(at(5), agent="AG-2"), cash) == 2
    assert fact("f.agents_90m", cashout(at(5), agent="AG-1"), cash) == 1
    assert fact("f.agents_90m", transfer(at(5)), cash) == 1
    assert fact("f.agents_90m", transfer(at(5)), []) == 0


def test_missing_key():
    # Current event has no value at the key -> missing, even for counts.
    assert fact("f.card_30m", transfer(at(5)), [card(at(0))]) is None
    assert fact("f.cp_senders_30m", card(at(5)), []) is None
    assert fact("f.dev_big_60m", cashout(at(5), amount=20000), []) is None  # no device_id
    # A past event with no value at the key never counts: MFS cash-outs carry no device_id.
    history = [cashout(at(0), amount=20000), transfer(at(1), amount=10000, device="D-1"),
               transfer(at(2), amount=9999, device="D-1"), transfer(at(3), amount=50000, device="D-2")]
    assert fact("f.dev_big_60m", transfer(at(5), device="D-1"), history) == 1


def test_distinct_counts_types_differ():
    l1, l2, l3 = login(at(0), True, device="7"), login(at(1), True, device="7"), login(at(2), True)
    l2["device_id"] = 7  # synthetic: an int and a string with the same digits are different values
    assert fact("f.devices_60m", transfer(at(5)), [l1, l2, l3]) == 3
    people = [login(at(0), True, device="D-1", customer="C-1"),
              transfer(at(1), device="D-1", customer="C-2", account="A-2"),
              login(at(2), False, device="D-1", customer="C-2"),
              login(at(3), True, device="D-9", customer="C-3")]
    assert fact("f.dev_people_60m", transfer(at(5), device="D-1"), people) == 2


def test_count_features():
    h = [bill(at(0)), bill(at(9)), bill(at(9), account="A-2")]
    assert fact("f.bills_20m", transfer(at(20)), h) == 2          # at(0) is exactly t-20: included
    assert fact("f.bills_20m", transfer(at(20, 1)), h) == 1       # one second later: out
    cards = [card(at(0), 50), card(at(6), 100), card(at(7), 101), card(at(8), 10, card_id="K-2")]
    current = card(at(10))
    assert fact("f.card_cnt_5m", current, cards) == 2             # 6 and 7 (and 8 is K-2)
    assert fact("f.card_count_10m", current, cards) == 3
    assert fact("f.card_txn_15m", current, cards) == 3
    assert fact("f.card_30m", current, cards) == 3
    assert fact("f.small_card_10m", current, cards) == 2          # 50 and 100 (<= 100)
    cash = [cashout(at(0)), cashout(at(5), account="A-2", customer="C-1"), cashout(at(8))]
    assert fact("f.cash_count_60m", transfer(at(10)), cash) == 3   # by customer
    assert fact("f.cashouts_10m", transfer(at(10)), cash) == 2     # by account
    logins = [login(at(0), False), login(at(10), False, device="D-2"), login(at(20), True),
              login(at(21), False, customer="C-2")]
    current = transfer(at(30), device="D-2")
    assert fact("f.failed_25m", current, logins) == 1             # at(10) only
    assert fact("f.failed_logins_30m", current, logins) == 2
    assert fact("f.failed_logins_20m", current, logins) == 1
    assert fact("f.dev_fail_30m", current, logins) == 1           # device D-2
    outs = [transfer(at(0)), card(at(1)), bill(at(2)), cashout(at(3)), login(at(4), True)]
    assert fact("f.out_cnt_60m", transfer(at(5)), outs) == 4
    for n in (10, 15, 20, 25, 30):
        assert fact(f"f.out_count_{n}m", transfer(at(5)), outs) == 4


def test_sum_features():
    h = [transfer(at(0), amount=100), login(at(1), False), transfer(at(2), amount=200, customer="C-2",
                                                                    account="A-2")]
    assert fact("f.cust_amt_60m", transfer(at(5)), h) == 100      # logins have no amount
    h = [transfer(at(0), amount=100, first_seen=None), transfer(at(1), amount=200, first_seen="2026-01-01"),
         cashout(at(2), amount=400)]
    assert fact("f.out_new_sum_90m", transfer(at(5)), h) == 100
    for n in (15, 30, 60, 90):
        assert fact(f"f.out_sum_{n}m", transfer(at(5)), h) == 700
    assert fact("f.out_sum_15m", transfer(at(5)), []) == 0


def test_max_features():
    h = [transfer(at(0), amount=300), transfer(at(1), amount=700), cashout(at(2), amount=900)]
    assert fact("f.tr_max_60m", transfer(at(5)), h) == 700
    assert fact("f.tr_max_60m", transfer(at(5)), []) is None
    assert fact("f.cash_max_45m", transfer(at(5)), h) == 900
    assert fact("f.cash_max_45m", transfer(at(50)), h) is None    # at(2) is 48 min before


def test_last_features_never_fall_back():
    h = [transfer(at(0), memo="old memo"), transfer(at(1))]       # latest has no memo
    assert fact("f.last_memo", transfer(at(5)), h) is None
    h = [transfer(at(0), memo="old memo"), transfer(at(1), memo=None)]  # latest memo null
    assert fact("f.last_memo", transfer(at(5)), h) is None
    h = [transfer(at(0), memo="tx"), cashout(at(1), memo="cash")]
    assert fact("f.last_memo", transfer(at(5)), h) == "tx"
    assert fact("f.last_out_memo", transfer(at(5)), h) == "cash"
    assert fact("f.last_memo", transfer(at(5)), []) is None
    resets = [ev("PASSWORD_RESET", at(0), customer=cust(), device_id="D", method="SMS_OTP"),
              ev("PASSWORD_RESET", at(1), customer=cust(), device_id="D", method="CALL_CENTER")]
    assert fact("f.last_reset_method", transfer(at(5)), resets) == "CALL_CENTER"
    changes = [ev("DEVICE_CHANGE", at(0), customer=cust(), old_device_id="D-1", new_device_id="D-2")]
    assert fact("f.new_device", transfer(at(5)), changes) == "D-2"
    assert fact("f.new_device", transfer(at(5), customer="C-2", account="A-2"), changes) is None


def test_mins_since_features():
    h = [login(at(0), False), login(at(3), True), transfer(at(4)),
         ev("SIM_SWAP", at(1), customer=cust()), ev("DEVICE_CHANGE", at(2), customer=cust(),
                                                   old_device_id="a", new_device_id="b"),
         ev("PASSWORD_RESET", at(2), customer=cust(), device_id="D", method="SMS_OTP")]
    current = transfer(at(5, 59))
    assert fact("f.mins_since_fail", current, h) == 5             # 5 min 59 s -> 5
    assert fact("f.mins_since_login", current, h) == 2
    assert fact("f.mins_since_out", current, h) == 1
    assert fact("f.mins_since_sim_swap", current, h) == 4
    assert fact("f.mins_since_device_change", current, h) == 3
    assert fact("f.mins_since_reset", current, h) == 3
    assert fact("f.mins_since_sim_swap", transfer(at(0, 59)), [ev("SIM_SWAP", at(0), customer=cust())]) == 0
    assert fact("f.mins_since_sim_swap", current, []) is None


def test_only_listed_windows_exist():
    assert fact("f.out_count_12m", transfer(at(5)), [transfer(at(0))]) is None
    assert fact("f.failed_logins_45m", transfer(at(5)), []) == 0
    assert "f.failed_logins_15m" not in features.FEATURES
    assert "f.out_sum_45m" not in features.FEATURES


# Evaluation: order, stop, facts output


def rule(rule_id, when, decision="HOLD", reason="NONE", stop=False, freeze=False):
    return {"id": rule_id, "when": when,
            "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


def compiled(raw_rules, fixtures):
    """Compile through compiler.py with fixture rule bodies (tests ordering + enabled)."""
    return compiler.compile_ruleset_with(
        {"version": "t", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": raw_rules},
        lambda rule_id, text: fixtures[rule_id])


TRUE = {"all": []}


def test_order_stop_and_combine():
    fixtures = {
        "B": rule("B", TRUE, "HOLD", "MULE_ACTIVITY"),
        "A": rule("A", TRUE, "APPROVE", "NONE"),
        "C": rule("C", TRUE, "DECLINE", "CARD_TESTING", stop=True, freeze=True),
        "D": rule("D", TRUE, "DECLINE", "DORMANT_REACTIVATION"),
        "Z": rule("Z", TRUE, "DECLINE", "ACCOUNT_TAKEOVER"),
    }
    raw = [{"id": "D", "priority": 30, "enabled": True, "text": ""},
           {"id": "C", "priority": 20, "enabled": True, "text": ""},
           {"id": "B", "priority": 10, "enabled": True, "text": ""},
           {"id": "A", "priority": 10, "enabled": True, "text": ""},     # tie: "A" < "B"
           {"id": "Z", "priority": 1, "enabled": False, "text": ""}]    # disabled: skipped
    rs = compiled(raw, fixtures)
    assert [r["id"] for r in rs.rules] == ["A", "B", "C", "D"]
    result = rules.evaluate(rs, transfer(at(0)), new_night())
    assert result.matched_rules == ["A", "B", "C"]        # C stops: D never evaluated
    assert result.decision == "DECLINE"
    assert result.reason_codes == ["CARD_TESTING"]   # only reasons of the winning DECLINE rules
    assert result.freeze is True
    # A stop rule that does not match has no effect.
    fixtures["C"] = rule("C", {"any": []}, "DECLINE", "CARD_TESTING", stop=True)
    result = rules.evaluate(compiled(raw, fixtures), transfer(at(0)), new_night())
    assert result.matched_rules == ["A", "B", "D"]
    # No match -> default.
    result = rules.evaluate(compiled([], {}), transfer(at(0)), new_night())
    assert (result.decision, result.reason_codes, result.matched_rules) == ("APPROVE", ["NONE"], [])
    # Only NONE reasons -> ["NONE"].
    assert rules.combine([rule("x", TRUE, "HOLD", "NONE")], {"decision": "APPROVE",
                                                              "reason": "NONE"}).reason_codes == ["NONE"]


def test_combine_reasons_only_from_winning_decision():
    """Organizer clarification: reason_codes come only from matched rules whose decision is the
    winning (strictest) one; matched_rules still lists every matched rule in evaluation order."""
    default = {"decision": "APPROVE", "reason": "NONE"}
    # (a) HOLD rule + DECLINE rule both match -> DECLINE, only the DECLINE rule's reason
    r = rules.combine([rule("H", TRUE, "HOLD", "MULE_ACTIVITY"),
                       rule("D", TRUE, "DECLINE", "ACCOUNT_TAKEOVER", freeze=True)], default)
    assert (r.decision, r.reason_codes, r.matched_rules, r.freeze) == \
        ("DECLINE", ["ACCOUNT_TAKEOVER"], ["H", "D"], True)
    # (b) two DECLINE rules with different reasons -> both, in evaluation order
    r = rules.combine([rule("D2", TRUE, "DECLINE", "CARD_TESTING"),
                       rule("H", TRUE, "HOLD", "MULE_ACTIVITY"),
                       rule("D1", TRUE, "DECLINE", "SOCIAL_ENGINEERING_SCAM"),
                       rule("D3", TRUE, "DECLINE", "CARD_TESTING")], default)
    assert (r.decision, r.reason_codes, r.matched_rules) == \
        ("DECLINE", ["CARD_TESTING", "SOCIAL_ENGINEERING_SCAM"], ["D2", "H", "D1", "D3"])
    # (c) APPROVE rule with a reason + HOLD rule -> HOLD with only the HOLD rule's reason
    r = rules.combine([rule("A", TRUE, "APPROVE", "DORMANT_REACTIVATION"),
                       rule("H", TRUE, "HOLD", "ACCOUNT_TAKEOVER")], default)
    assert (r.decision, r.reason_codes, r.matched_rules) == ("HOLD", ["ACCOUNT_TAKEOVER"], ["A", "H"])
    # NONE among the winning rules is dropped unless it is the only one
    r = rules.combine([rule("H1", TRUE, "HOLD", "NONE"), rule("H2", TRUE, "HOLD", "MULE_ACTIVITY")],
                      default)
    assert r.reason_codes == ["MULE_ACTIVITY"]
    r = rules.combine([rule("D", TRUE, "DECLINE", "NONE"), rule("H", TRUE, "HOLD", "MULE_ACTIVITY")],
                      default)
    assert (r.decision, r.reason_codes) == ("DECLINE", ["NONE"])
    # Through the pipeline: freeze still applies, matched_rules lists both
    night = new_night()
    night.ruleset = compiled(
        [{"id": "H", "priority": 1, "enabled": True, "text": ""},
         {"id": "D", "priority": 2, "enabled": True, "text": ""}],
        {"H": rule("H", TRUE, "HOLD", "MULE_ACTIVITY"),
         "D": rule("D", TRUE, "DECLINE", "ACCOUNT_TAKEOVER", freeze=True)})
    status, body = night.process(transfer(at(0), amount=100))
    assert (body["decision"], body["reason_codes"], body["matched_rules"], body["actions"],
            body["balance_after"]) == ("DECLINE", ["ACCOUNT_TAKEOVER"], ["H", "D"],
                                       [{"type": "FREEZE", "account_id": "A-1"}], 50000)


def test_facts_output():
    fixtures = {
        "R1": rule("R1", {"all": [{"fact": "event.amount", "op": "gte", "value": 1},
                                  {"fact": "f.out_count_10m", "op": "gte", "value": 0},
                                  {"not": {"fact": "account.balance", "op": "lt", "value": 0}},
                                  {"fact": "risk.score", "op": "gt", "value": 5},
                                  {"fact": "f.out_count_12m", "op": "gt", "value": 5}]},
                   stop=True),
        "R2": rule("R2", {"fact": "f.tr_max_60m", "op": "gte", "value": 1}),   # after a stop rule
        "R3": rule("R3", {"fact": "f.bills_20m", "op": "gte", "value": 0}),    # disabled
    }
    raw = [{"id": "R1", "priority": 1, "enabled": True, "text": ""},
           {"id": "R2", "priority": 2, "enabled": True, "text": ""},
           {"id": "R3", "priority": 3, "enabled": False, "text": ""}]
    result = rules.evaluate(compiled(raw, fixtures), transfer(at(0)), new_night())
    # event.* and unknown names are not output; rules after a stop still count;
    # disabled rules do not; a missing feature is output as null.
    assert result.facts == {"f.out_count_10m": 0, "account.balance": 50000, "f.tr_max_60m": None}
    assert result.matched_rules == []        # risk.score is missing -> gt is false


def test_pipeline_facts_and_untouched_balance():
    """Features see history from before the RULES_UPDATE; balance is read before step 7."""
    night = new_night()
    night.process(login(at(0), False))
    night.process(login(at(1), False))
    raw = {"version": "v2", "default": {"decision": "APPROVE", "reason": "NONE"},
           "rules": [{"id": "R", "priority": 1, "enabled": True, "text": "..."}]}
    ruleset = compiler.compile_ruleset_with(raw, lambda rule_id, text: rule(
        rule_id, {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                          {"fact": "account.balance", "op": "gte", "value": 50000}]},
        "HOLD", "ACCOUNT_TAKEOVER"))
    night.process(ev("RULES_UPDATE", at(2), rules=raw), ruleset)
    status, body = night.process(transfer(at(3), amount=50000))
    assert body["decision"] == "HOLD" and body["balance_after"] == 0
    assert body["facts"] == {"f.failed_logins_45m": 2, "account.balance": 50000}
    # Money-in and step 2/3 responses never reach the rules: no facts.
    status, body = night.process(transfer(at(4), amount=1))
    assert body["reason_codes"] == ["INSUFFICIENT_FUNDS"] and "facts" not in body


def run_all():
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("ok  ", name)
        except Exception as e:
            failed += 1
            print("FAIL", name, "->", type(e).__name__, e)
            import traceback
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if run_all() else 0)