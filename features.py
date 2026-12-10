"""Night Watch - facts and features (Rule Language 1.5, 1.6 and the keyword table, section 2).

A fact is read by its keyword:
  event.<path>   a field of the current event              -> event_field()
  built-in       account.balance, txn.*, counterparty.*    -> BUILTINS
  feature        f.<name>, computed from the night history -> FEATURES + compute_feature()

Missing is represented by None everywhere: a missing fact and a null fact behave
the same in every operator (Rule Language 1.4), and both are output as null.

night.history holds every valid, non-duplicate, processed event in seq order
(given-up, invalid and duplicate deliveries are never in it). The current event
is NOT in it yet: engine.py appends it after deciding (Rule Language 1.6 item 1).
"""
import json
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from typing import Callable

MONEY_OUT = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})


# =============================================================================
# Small helpers
# =============================================================================

def json_type(v) -> str:
    """The JSON type of a value. Rule Language 1.4: booleans are not numbers."""
    if v is None:
        return "null"
    if isinstance(v, bool):  # must come before int: bool is a subclass of int
        return "boolean"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


def typed_key(v):
    """Hashable identity where values of different types differ ("7" != 7, true != 1)."""
    return json_type(v), json.dumps(v, sort_keys=True)


def get_path(obj, path: str):
    """Value at a dotted path ("customer.id"); None if absent or null on the way."""
    for part in path.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return None
        obj = obj[part]
    return obj


@lru_cache(maxsize=200_000)
def ts_seconds(ts: str) -> int:
    """Epoch seconds of a validated "YYYY-MM-DDTHH:MM:SS+06:00" timestamp."""
    return int(datetime.fromisoformat(ts).timestamp())


def is_number(v) -> bool:
    return json_type(v) == "number"


# =============================================================================
# 1. Event fields: event.<path>   (Rule Language 1.5 item 1, keyword table "Event fields")
# =============================================================================

# Only these paths are keywords. Anything else (event.session_id, event.ts, unknown
# extra fields) is not in the table and therefore counts as missing (Rule Language 1.5).
EVENT_KEYWORDS = frozenset("event." + p for p in [
    "type", "amount", "account_id",
    "customer.id", "customer.segment", "customer.age_band", "customer.account_age_days",
    "customer.last_active_days", "customer.avg_monthly_out", "customer.home_geo",
    "geo", "device_id", "rail", "memo",
    "counterparty.account_id", "counterparty.bank", "counterparty.name", "counterparty.first_seen",
    "agent_id", "card_id", "merchant.id", "merchant.category", "merchant.country", "entry_mode",
    "biller_category", "source", "source_country", "success",
    "old_device_id", "new_device_id", "method",
    "beneficiary.account_id", "beneficiary.bank", "beneficiary.name",
    "ref_seq", "verdict",
])


def event_field(event: dict, name: str):
    """A path that is absent in this event, or null, is missing (None)."""
    if name not in EVENT_KEYWORDS:
        return None
    return get_path(event, name[len("event."):])


# =============================================================================
# 2. Built-in facts   (Rule Language 1.5 item 2)
# =============================================================================

def _account_balance(event, night):
    # Available balance just before this event. Money-out only.
    # Step 4 runs before step 7 applies this event, so .available is still "before".
    if event["type"] not in MONEY_OUT:
        return None
    account = night.accounts.get(event.get("account_id"))
    return account.available if account is not None else None


def _txn_hour(event, night):
    # Hour on a Dhaka clock. Every ts is sent in +06:00, so it is the HH of the string.
    if event["type"] not in MONEY_OUT:
        return None
    return int(event["ts"][11:13])


def _txn_geo_is_home(event, night):
    # Only money-out events that carry a geo: TRANSFER and MFS_CASHOUT.
    if event["type"] not in MONEY_OUT or "geo" not in event:
        return None
    home = get_path(event, "customer.home_geo")
    if event["geo"] is None or home is None:
        return None
    return event["geo"] == home  # exact string equality


def _txn_amount_pct(event, night):
    # floor(amount * 100 / max(1, avg_monthly_out)). Money-out only.
    if event["type"] not in MONEY_OUT:
        return None
    amount, avg = event.get("amount"), get_path(event, "customer.avg_monthly_out")
    if not is_number(amount) or not is_number(avg):
        return None
    return (amount * 100) // max(1, avg)  # integer floor division, exact for big ints


def _cp_is_new(event, night):
    if event["type"] != "TRANSFER":
        return None
    return get_path(event, "counterparty.first_seen") is None


def _cp_first_seen_days(event, night):
    # Calendar days in Dhaka between first_seen and the event's own date.
    if event["type"] != "TRANSFER":
        return None
    first_seen = get_path(event, "counterparty.first_seen")
    if first_seen is None:
        return None
    event_day = date.fromisoformat(event["ts"][:10])  # ts is Dhaka time already
    return (event_day - date.fromisoformat(first_seen)).days


def _cp_confirmed_fraud(event, night):
    # Problem Statement 10.4: true once a FRAUD verdict named a transfer to this payee.
    if event["type"] != "TRANSFER":
        return None
    return get_path(event, "counterparty.account_id") in night.fraud_payees


def _cp_mins_since_beneficiary_add(event, night):
    # Latest earlier BENEFICIARY_ADD of the same customer whose beneficiary.account_id
    # equals this counterparty.account_id. Whole minutes, rounded down. Missing if never.
    if event["type"] != "TRANSFER":
        return None
    customer = get_path(event, "customer.id")
    payee = get_path(event, "counterparty.account_id")
    if customer is None or payee is None:
        return None
    for past in reversed(night.history):
        if (past["type"] == "BENEFICIARY_ADD"
                and typed_key(get_path(past, "customer.id")) == typed_key(customer)
                and typed_key(get_path(past, "beneficiary.account_id")) == typed_key(payee)):
            return (ts_seconds(event["ts"]) - ts_seconds(past["ts"])) // 60
    return None


BUILTINS: dict[str, Callable] = {
    "account.balance": _account_balance,
    "txn.hour": _txn_hour,
    "txn.geo_is_home": _txn_geo_is_home,
    "txn.amount_pct_of_monthly_avg": _txn_amount_pct,
    "counterparty.is_new": _cp_is_new,
    "counterparty.first_seen_days": _cp_first_seen_days,
    "counterparty.confirmed_fraud": _cp_confirmed_fraud,
    "counterparty.mins_since_beneficiary_add": _cp_mins_since_beneficiary_add,
}


# =============================================================================
# 3. Features: f.<name>   (Rule Language 1.6 and the keyword table)
# =============================================================================

@dataclass(frozen=True)
class Feature:
    agg: str                  # count | distinct | sum | max | last | mins_since
    types: frozenset          # event types that count
    key: str                  # path shared with the current event (same account, card, ...)
    window: int | None = None  # minutes; None = no window (last / mins_since)
    include_current: bool = False  # "The current event also counts if it qualifies"
    field: str | None = None  # what distinct / last read; sum / max read "amount"
    where: Callable | None = None  # extra filter on a counted event


OUT = MONEY_OUT  # transfers, MFS cash-outs, card payments, bill payments


def _failed(e):  # "whose event.success equals false" (strictly the boolean false)
    return e.get("success") is False


def _succeeded(e):
    return e.get("success") is True


def _amount_at_least_10000(e):
    return is_number(e.get("amount")) and e["amount"] >= 10000


def _amount_at_most_100(e):
    return is_number(e.get("amount")) and e["amount"] <= 100


def _first_seen_missing(e):  # "whose counterparty.first_seen is missing or null"
    return get_path(e, "counterparty.first_seen") is None


def C(types):
    return frozenset(types)


FEATURES: dict[str, Feature] = {
    "f.agents_90m": Feature("distinct", C({"MFS_CASHOUT"}), "account_id", 90, True, "agent_id"),
    "f.bills_20m": Feature("count", C({"BILL_PAY"}), "account_id", 20),
    "f.card_30m": Feature("count", C({"CARD_TXN"}), "card_id", 30),
    "f.card_cnt_5m": Feature("count", C({"CARD_TXN"}), "card_id", 5),
    "f.card_count_10m": Feature("count", C({"CARD_TXN"}), "card_id", 10),
    "f.card_max_120m": Feature("max", C({"CARD_TXN"}), "card_id", 120, True),
    "f.card_max_30m": Feature("max", C({"CARD_TXN"}), "card_id", 30),
    "f.card_txn_15m": Feature("count", C({"CARD_TXN"}), "card_id", 15),
    "f.cash_count_60m": Feature("count", C({"MFS_CASHOUT"}), "customer.id", 60),
    "f.cash_max_45m": Feature("max", C({"MFS_CASHOUT"}), "account_id", 45),
    "f.cashouts_10m": Feature("count", C({"MFS_CASHOUT"}), "account_id", 10),
    "f.cp_senders_30m": Feature("distinct", C({"TRANSFER"}), "counterparty.account_id", 30, True,
                                "account_id"),
    "f.cust_amt_60m": Feature("sum", C({"TRANSFER", "LOGIN"}), "customer.id", 60),
    "f.dev_big_60m": Feature("count", C({"TRANSFER", "MFS_CASHOUT"}), "device_id", 60,
                             where=_amount_at_least_10000),
    "f.dev_fail_30m": Feature("count", C({"LOGIN"}), "device_id", 30, where=_failed),
    "f.dev_people_60m": Feature("distinct", C({"LOGIN", "TRANSFER"}), "device_id", 60,
                                field="customer.id"),
    "f.devices_60m": Feature("distinct", C({"LOGIN"}), "customer.id", 60, field="device_id"),
    "f.failed_25m": Feature("count", C({"LOGIN"}), "customer.id", 25, where=_failed),
    "f.last_memo": Feature("last", C({"TRANSFER"}), "account_id", field="memo"),
    "f.last_out_memo": Feature("last", C({"TRANSFER", "MFS_CASHOUT"}), "account_id", field="memo"),
    "f.last_reset_method": Feature("last", C({"PASSWORD_RESET"}), "customer.id", field="method"),
    "f.mins_since_device_change": Feature("mins_since", C({"DEVICE_CHANGE"}), "customer.id"),
    "f.mins_since_fail": Feature("mins_since", C({"LOGIN"}), "customer.id", where=_failed),
    "f.mins_since_login": Feature("mins_since", C({"LOGIN"}), "customer.id", where=_succeeded),
    "f.mins_since_out": Feature("mins_since", OUT, "account_id"),
    "f.mins_since_reset": Feature("mins_since", C({"PASSWORD_RESET"}), "customer.id"),
    "f.mins_since_sim_swap": Feature("mins_since", C({"SIM_SWAP"}), "customer.id"),
    "f.new_device": Feature("last", C({"DEVICE_CHANGE"}), "customer.id", field="new_device_id"),
    "f.out_cnt_60m": Feature("count", OUT, "account_id", 60),
    "f.out_new_sum_90m": Feature("sum", C({"TRANSFER"}), "account_id", 90,
                                 where=_first_seen_missing),
    "f.out_sum_30m_inc": Feature("sum", OUT, "account_id", 30, True),
    "f.payers_60m": Feature("distinct", C({"TRANSFER"}), "counterparty.account_id", 60,
                            field="account_id"),
    "f.senders_15m": Feature("distinct", C({"TRANSFER"}), "counterparty.account_id", 15, True,
                             "account_id"),
    "f.senders_to_cp_60m": Feature("distinct", C({"TRANSFER"}), "counterparty.account_id", 60,
                                   True, "account_id"),
    "f.small_card_10m": Feature("count", C({"CARD_TXN"}), "card_id", 10,
                                where=_amount_at_most_100),
    "f.tr_max_60m": Feature("max", C({"TRANSFER"}), "account_id", 60),
}

# {N} families: only the listed windows exist (keyword table).
for n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{n}m"] = Feature("count", C({"LOGIN"}), "customer.id", n,
                                                where=_failed)
for n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{n}m"] = Feature("count", OUT, "account_id", n)
for n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{n}m"] = Feature("sum", OUT, "account_id", n)


def compute_feature(spec: Feature, event: dict, night):
    # Rule Language 1.6 item 3: if the current event has no value at the key, missing.
    key_value = get_path(event, spec.key)
    if key_value is None:
        return None
    key = typed_key(key_value)
    now = ts_seconds(event["ts"])

    def qualifies(e) -> bool:
        if e["type"] not in spec.types:
            return False
        # A past event with no value at the key never counts (None != a real key).
        if get_path(e, spec.key) is None or typed_key(get_path(e, spec.key)) != key:
            return False
        if spec.where is not None and not spec.where(e):
            return False
        # Rule Language 1.6 item 4: ts in [t - W, t], both ends included.
        if spec.window is not None and not (now - spec.window * 60 <= ts_seconds(e["ts"]) <= now):
            return False
        return True

    counted = [e for e in night.history if qualifies(e)]  # history is in seq (= time) order
    if spec.include_current and qualifies(event):
        counted.append(event)

    if spec.agg == "count":
        return len(counted)                              # 0 if none
    if spec.agg == "distinct":
        values = (get_path(e, spec.field) for e in counted)
        return len({typed_key(v) for v in values if v is not None})  # types differ
    if spec.agg == "sum":
        return sum(e["amount"] for e in counted if is_number(e.get("amount")))  # skip no amount
    if spec.agg == "max":
        amounts = [e["amount"] for e in counted if is_number(e.get("amount"))]
        return max(amounts) if amounts else None         # missing if none
    if spec.agg == "last":
        # The LATEST qualifying event decides; if it has no value there, missing.
        # We never fall back to an older event.
        return get_path(counted[-1], spec.field) if counted else None
    if spec.agg == "mins_since":
        # Whole minutes, rounded down, from the latest qualifying event.
        return (now - ts_seconds(counted[-1]["ts"])) // 60 if counted else None
    raise ValueError(f"unknown aggregation {spec.agg}")


# =============================================================================
# Facts output   (Problem Statement 8.2 "facts")
# =============================================================================

def is_output_keyword(name: str) -> bool:
    """Built-ins and features go into "facts"; event.* fields and unknown names never do."""
    return name in BUILTINS or name in FEATURES


def get_fact(name: str, event: dict, night):
    """Value of any keyword for this event, None if missing. Unknown names are missing."""
    if name.startswith("event."):
        return event_field(event, name)
    if name in BUILTINS:
        return BUILTINS[name](event, night)
    if name in FEATURES:
        return compute_feature(FEATURES[name], event, night)
    return None  # Rule Language 1.6 item 5: never compute what the table does not define


def names_read(ruleset) -> list:
    """Every built-in/feature read by an enabled rule of the live ruleset, in first-seen order.

    ruleset.rules only holds enabled rules (compiler.py drops disabled ones), and rules
    after a stop rule still count: they are enabled rules of the live ruleset.
    """
    names = []

    def walk(cond):
        if not isinstance(cond, dict):
            return
        if "fact" in cond:
            if is_output_keyword(cond["fact"]) and cond["fact"] not in names:
                names.append(cond["fact"])
        for child in cond.get("all", []) + cond.get("any", []):
            walk(child)
        if "not" in cond:
            walk(cond["not"])

    for rule in ruleset.rules:
        walk(rule["when"])
    return names


def facts_for(ruleset, event: dict, night) -> dict:
    """The "facts" object of this response: {keyword: value or None}."""
    return {name: get_fact(name, event, night) for name in names_read(ruleset)}