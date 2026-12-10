"""Night Watch - the bank of one night: accounts, ledger, holds, freezes, history.

Night.process(event, compiled) is called by main.py exactly once per seq, in seq
order, for valid events only. It returns (status, body). It never awaits, so it
runs atomically inside the session lock. For SESSION_START and RULES_UPDATE,
main.py compiles the ruleset BEFORE the event's turn and passes the result in
`compiled` (a compiler.CompiledRuleset, or None if compilation failed).

Money pipeline: Problem Statement 10.2. Holds: 10.3. Verdicts: 10.4. Freeze: 10.5.
"""
from dataclasses import dataclass

import compiler
import rules

MONEY_IN_EVENTS = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT_EVENTS = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY_EVENTS = MONEY_IN_EVENTS | MONEY_OUT_EVENTS


def ack_body() -> dict:
    return {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


@dataclass
class Account:
    account_id: str
    customer_id: str
    available: int        # balance after every approved debit, reserved hold and credit
    frozen: bool = False


@dataclass
class Hold:
    seq: int              # the held event
    account_id: str       # whose money is reserved
    amount: int
    receiver_id: str | None  # INTERNAL transfer payee, credited if the verdict is LEGIT
    open: bool = True


class Night:
    def __init__(self):
        self.started = False
        self.config = None
        self.gap_timeout_ms = 1500
        self.hold_capacity = 0
        self.accounts: dict[str, Account] = {}
        self.ruleset = compiler.EMPTY_RULESET   # the live compiled ruleset
        self.holds: dict[int, Hold] = {}        # seq -> hold (only final HOLDs)
        self.holds_used: dict[str, int] = {}    # Dhaka hour "YYYY-MM-DDTHH" -> holds taken
        self.history: list[dict] = []           # every processed event, in seq order
        self.events_by_seq: dict[int, dict] = {}
        self.fraud_payees: set[str] = set()     # payees confirmed by a FRAUD verdict

    # ------------------------------------------------------------------ entry
    def process(self, event: dict, compiled=None):
        kind = event["type"]
        if kind == "SESSION_START":
            status, body = self._session_start(event, compiled)
        elif kind == "RULES_UPDATE":
            status, body = self._install_rules(event["rules"], compiled, first=False)
        elif kind == "ANALYST_VERDICT":
            status, body = self._verdict(event)
        elif kind in MONEY_EVENTS:
            status, body = 200, self._money(event)
        else:
            status, body = 200, ack_body()  # LOGIN, SIM_SWAP, ... only go into history
        # Appended after deciding, so features of this event only see earlier events.
        self.history.append(event)
        self.events_by_seq[event["seq"]] = event
        return status, body

    # ------------------------------------------------------------ non-money
    def _session_start(self, event: dict, compiled):
        if self.started:  # a second SESSION_START in the same night changes nothing
            return 200, ack_body()
        self.started = True
        config = event["config"]
        self.config = config
        self.gap_timeout_ms = config["gap_timeout_ms"]
        self.hold_capacity = config["hold_capacity_per_hour"]
        for a in config["accounts"]:
            self.accounts[a["account_id"]] = Account(a["account_id"], a["customer_id"], a["balance"])
        return self._install_rules(config["rules"], compiled, first=True)

    def _install_rules(self, raw_ruleset: dict, compiled, first: bool):
        """Rule Language 1.8: on failure answer 422; the event still takes its turn."""
        if compiled is not None:
            self.ruleset = compiled
            return 200, ack_body()
        if first:  # failed SESSION_START: night exists, no rules, every event gets the default
            self.ruleset = compiler.default_only(raw_ruleset)
        # failed RULES_UPDATE: the previous ruleset stays in force
        return 422, {"error": "COMPILATION_FAILED"}

    def _verdict(self, event: dict):
        """Problem Statement 10.4."""
        ref_seq, verdict = event["ref_seq"], event["verdict"]
        hold = self.holds.get(ref_seq)
        if hold is not None and hold.open:
            hold.open = False
            if verdict == "FRAUD":   # released: the reservation goes back to the sender
                self.accounts[hold.account_id].available += hold.amount
            else:                    # LEGIT, captured: the reservation becomes a debit
                if hold.receiver_id is not None:
                    self.accounts[hold.receiver_id].available += hold.amount
        if verdict == "FRAUD":
            target = self.events_by_seq.get(ref_seq)
            if target is not None and target["type"] == "TRANSFER":
                self.fraud_payees.add(target["counterparty"]["account_id"])
        return 200, ack_body()

    # ---------------------------------------------------------------- money
    def _money(self, event: dict) -> dict:
        """The decision pipeline, Problem Statement 10.2 steps 1-7."""
        amount = event["amount"]
        account = self.accounts[event["account_id"]]

        # Step 1: money coming in. Always credited, even into a frozen account.
        if event["type"] in MONEY_IN_EVENTS:
            account.available += amount
            return money_body("APPROVE", ["NONE"], [], [], account.available, None,
                              f"APPROVE: {event['type']} of {amount} credited to "
                              f"{account.account_id}; money coming in is not checked by rules.")

        # Step 2: frozen account.
        if account.frozen:
            return money_body("DECLINE", ["ACCOUNT_FROZEN"], [], [], account.available, None,
                              f"DECLINE: account {account.account_id} is frozen.")

        # Step 3: funds.
        if account.available < amount:
            return money_body("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], account.available, None,
                              f"DECLINE: available balance {account.available} is lower "
                              f"than the amount {amount}.")

        # Step 4: rule engine.
        result = rules.evaluate(self.ruleset, event, self)
        decision, reason_codes = result.decision, result.reason_codes
        explanation = rules.explain(result)

        # Step 5: hold capacity, per Dhaka hour of the event's ts.
        if decision == "HOLD":
            hour = event["ts"][:13]  # "YYYY-MM-DDTHH"; every ts is sent in +06:00
            if self.holds_used.get(hour, 0) >= self.hold_capacity:
                decision, reason_codes = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
                explanation += (f" Turned into APPROVE: the analysts' capacity of "
                                f"{self.hold_capacity} holds for hour {hour[11:13]}:00 is used up.")
            else:
                self.holds_used[hour] = self.holds_used.get(hour, 0) + 1

        # Step 6: freeze, only if the final decision is DECLINE.
        actions = []
        if decision == "DECLINE" and result.freeze:
            account.frozen = True
            actions = [{"type": "FREEZE", "account_id": account.account_id}]
            explanation += f" Account {account.account_id} frozen."

        # Step 7: apply the money effect.
        receiver = None
        if event["type"] == "TRANSFER" and event["rail"] == "INTERNAL":
            receiver = self.accounts[event["counterparty"]["account_id"]]
        if decision == "APPROVE":
            account.available -= amount
            if receiver is not None:  # an approved INTERNAL transfer credits immediately
                receiver.available += amount
        elif decision == "HOLD":
            account.available -= amount  # reserved until a verdict
            self.holds[event["seq"]] = Hold(event["seq"], account.account_id, amount,
                                            receiver.account_id if receiver else None)
        # DECLINE changes no balance.

        return money_body(decision, reason_codes, result.matched_rules, actions,
                          account.available, result.facts, explanation)


def money_body(decision, reason_codes, matched_rules, actions, balance_after, facts, explanation):
    """Response of a money event. `facts` is None when the event did not reach the rules."""
    body = {
        "decision": decision,
        "reason_codes": list(reason_codes),
        "matched_rules": list(matched_rules),
        "actions": actions,
        "balance_after": balance_after,
    }
    if facts is not None:
        body["facts"] = facts
    body["explanation"] = explanation
    return body