"""Live tests against a DEPLOYED Night Watch server (standard library + threads only).

Usage:  python live_test.py BASE_URL
        python live_test.py https://bytecity.onrender.com
Every expected value below is computed by hand from the Problem Statement and
the Rule Language; the comment next to each check says which rule gives it.
Each scenario uses its own fresh session_id. Scenarios 6 and 7 need the server's
LLM compiler (OPENAI_API_KEY set on the server).
"""
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

BASE_URL = ""
RUN = uuid.uuid4().hex[:8]
DHAKA = timezone(timedelta(hours=6))
T0 = datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA)
HTTP_TIMEOUT_S = 15
LIMIT_S = 8.0

# =============================================================================
# HTTP + bookkeeping
# =============================================================================

PASSED, FAILED = [0], [0]
LATENCIES = []  # every request's time, checked against the 8 s limit per scenario


def post(event):
    """POST /decide. event is a dict or raw bytes. Returns (status, body, seconds)."""
    data = event if isinstance(event, bytes) else json.dumps(event).encode()
    req = urllib.request.Request(BASE_URL + "/decide", data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except Exception as e:
        seconds = time.monotonic() - started
        LATENCIES.append(seconds)
        return None, f"{type(e).__name__}: {e}", seconds
    seconds = time.monotonic() - started
    LATENCIES.append(seconds)
    try:
        return status, json.loads(raw), seconds
    except ValueError:
        return status, raw.decode(errors="replace"), seconds


def concurrent(jobs):
    """jobs: list of (delay_s, event). All threads start together (barrier), each
    sleeps its delay, then posts. Returns results in job order."""
    results = [None] * len(jobs)
    barrier = threading.Barrier(len(jobs))

    def worker(i, delay, event):
        barrier.wait()
        if delay:
            time.sleep(delay)
        results[i] = post(event)

    threads = [threading.Thread(target=worker, args=(i, d, e)) for i, (d, e) in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def check(name, ok, detail=""):
    if ok:
        PASSED[0] += 1
        print(f"  PASS  {name}")
    else:
        FAILED[0] += 1
        print(f"  FAIL  {name}   {detail}")


def check_body(name, result, status=200, **expected):
    """Compare status and the given body fields (JSON-strict: true != 1)."""
    got_status, body, seconds = result
    problems = []
    if got_status != status:
        problems.append(f"status {got_status} != {status}")
    body = body if isinstance(body, dict) else {"<raw>": body}
    for key, value in expected.items():
        key = {"facts_": "facts"}.get(key, key)
        if json.dumps(body.get(key), sort_keys=True) != json.dumps(value, sort_keys=True):
            problems.append(f"{key}: got {json.dumps(body.get(key))}, expected {json.dumps(value)}")
    check(name, not problems, "; ".join(problems) + f"  (body: {json.dumps(body)[:300]})")


def sid(name):
    return f"LIVE-{RUN}-{name}"


# =============================================================================
# Event builders
# =============================================================================

def ts(minutes=0, seconds=0):
    return (T0 + timedelta(minutes=minutes, seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S+06:00")


def customer(cid="C-1"):
    return {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1000,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}


DEFAULT_RULES = {"version": "empty", "default": {"decision": "APPROVE", "reason": "NONE"},
                 "rules": []}


def start(session, accounts, rules=None, cap=5):
    return {"session_id": session, "seq": 1, "type": "SESSION_START", "ts": ts(0),
            "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(360), "hold_capacity_per_hour": cap,
                       "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": a, "customer_id": c, "balance": b}
                                    for a, c, b in accounts],
                       "rules": rules or DEFAULT_RULES}}


def transfer(session, seq, minute, amount, account="A-1", cid="C-1", payee="X-1",
             bank="Eastern Bank", name="Shop", first_seen="2026-11-01", rail="NPSB"):
    return {"session_id": session, "seq": seq, "type": "TRANSFER", "ts": ts(minute),
            "received_at": ts(minute, 2), "customer": customer(cid), "account_id": account,
            "amount": amount, "rail": rail, "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": payee, "bank": bank, "name": name,
                             "first_seen": first_seen},
            "memo": "live test"}


def event(session, seq, minute, kind, **fields):
    e = {"session_id": session, "seq": seq, "type": kind, "ts": ts(minute),
         "received_at": ts(minute, 1)}
    e.update(fields)
    return e


ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def check_ack(name, result):
    check_body(name, result, 200, decision="ACK", reason_codes=["NONE"], matched_rules=[],
               actions=[])


# =============================================================================
# Scenarios
# =============================================================================

def scenario_concurrency():
    s = sid("rush")
    check_ack("SESSION_START", post(start(s, [("A-1", "C-1", 1000)])))
    # 30 transfers of 100 from balance 1000, seqs 2..31, all at once.
    # Problem Statement 10.2: processed in seq order; step 3 declines once available < 100.
    results = concurrent([(0, transfer(s, seq, seq, 100)) for seq in range(2, 32)])
    approved = [r for r in results if isinstance(r[1], dict) and r[1].get("decision") == "APPROVE"]
    declined = [r for r in results if isinstance(r[1], dict)
                and r[1].get("reason_codes") == ["INSUFFICIENT_FUNDS"]]
    check("exactly 10 APPROVE", len(approved) == 10, f"got {len(approved)}")
    check("exactly 20 DECLINE INSUFFICIENT_FUNDS", len(declined) == 20, f"got {len(declined)}")
    # seq 2..11 approved: balance_after = 1000 - 100*(seq-1); seq 12..31: DECLINE, balance 0
    wrong = []
    for seq, (status, body, _) in zip(range(2, 32), results):
        if seq <= 11:
            exp = ("APPROVE", ["NONE"], 1000 - 100 * (seq - 1))
        else:
            exp = ("DECLINE", ["INSUFFICIENT_FUNDS"], 0)
        got = (body.get("decision"), body.get("reason_codes"), body.get("balance_after")) \
            if isinstance(body, dict) else body
        if status != 200 or got != exp:
            wrong.append(f"seq {seq}: {got} != {exp}")
    check("every seq gets the seq-order answer", not wrong, "; ".join(wrong[:5]))
    check("all 30 answered under 8 s", all(r[2] < LIMIT_S for r in results),
          f"max {max(r[2] for r in results):.2f}s")
    # Ledger after the rush: 0 available; a salary of 50 makes it exactly 50.
    check_body("balance is 0 after the rush (transfer of 1 declined)",
               post(transfer(s, 32, 40, 1)), decision="DECLINE",
               reason_codes=["INSUFFICIENT_FUNDS"], balance_after=0)
    check_body("salary credit -> 50", post(event(s, 33, 41, "SALARY_CREDIT", customer=customer(),
                                                 account_id="A-1", amount=50, source="Employer")),
               decision="APPROVE", reason_codes=["NONE"], balance_after=50)


def scenario_out_of_order():
    s = sid("gap")
    check_ack("SESSION_START", post(start(s, [("A-1", "C-1", 1000)])))
    amounts = {2: 100, 3: 50, 4: 200, 5: 300, 6: 400}
    # Sent as 6, 5, 4, 2 (50 ms apart); seq 3 is lost.
    order = [6, 5, 4, 2]
    started = time.monotonic()
    results = dict(zip(order, concurrent([(i * 0.05, transfer(s, seq, seq, amounts[seq]))
                                          for i, seq in enumerate(order)])))
    gave_up_at = time.monotonic()
    # Seq order without seq 3: 1000-100=900, -200=700, -300=400, -400=0
    check_body("seq 2 APPROVE 900", results[2], decision="APPROVE", balance_after=900)
    check_body("seq 4 APPROVE 700 (after seq 3 given up)", results[4], decision="APPROVE",
               balance_after=700)
    check_body("seq 5 APPROVE 400", results[5], decision="APPROVE", balance_after=400)
    check_body("seq 6 APPROVE 0", results[6], decision="APPROVE", balance_after=0)
    waited = results[4][2]
    # Section 6.2: gap_timeout_ms 1500 -> seq 4..6 wait about 1.5 s, never past 8 s
    check("seq 4..6 waited for the gap timeout (1.2 s .. 8 s)", 1.2 <= waited < LIMIT_S,
          f"waited {waited:.2f}s")
    check("seq 2 answered without waiting for the gap", results[2][2] < 1.2,
          f"{results[2][2]:.2f}s")
    # A late copy arrives at least 4 s after its slot was given up -> 409 STALE_SEQ
    time.sleep(max(0.0, 5.0 - (time.monotonic() - gave_up_at)))
    check_body("late seq 3 after ~5 s -> 409 STALE_SEQ", post(transfer(s, 3, 3, amounts[3])),
               409, error="STALE_SEQ")
    # The lost seq never touched money: available is still 0.
    check_body("seq 3 never debited (balance still 0)", post(transfer(s, 7, 7, 1)),
               decision="DECLINE", reason_codes=["INSUFFICIENT_FUNDS"], balance_after=0)
    print(f"  (gap scenario wall time before the late copy: {gave_up_at - started:.2f}s)")


def scenario_idempotency():
    s = sid("idem")
    first_start = post(start(s, [("A-1", "C-1", 1000)]))
    check_ack("SESSION_START", first_start)
    again = post(start(s, [("A-1", "C-1", 1000)]))
    check("duplicate SESSION_START -> identical answer", again[:2] == first_start[:2])
    original = transfer(s, 2, 2, 100)
    first = post(original)
    check_body("seq 2 APPROVE 900", first, decision="APPROVE", balance_after=900)
    dup = dict(original, received_at=ts(9, 59))  # received_at is not part of the payload
    second = post(dup)
    check("duplicate (other received_at) -> identical status and body",
          second[:2] == first[:2], f"{second[:2]} vs {first[:2]}")
    check_body("same seq, different amount -> 409 PAYLOAD_MISMATCH", post(transfer(s, 2, 2, 101)),
               409, error="PAYLOAD_MISMATCH")
    # seq 4 sent twice while seq 3 is missing; a mismatching seq 4 meanwhile; seq 3 at 0.4 s.
    seq4 = transfer(s, 4, 4, 200)
    results = concurrent([(0, seq4), (0.1, seq4), (0.2, transfer(s, 4, 4, 201)),
                          (0.4, transfer(s, 3, 3, 300))])
    # Seq order: seq 3: 900-300=600, seq 4: 600-200=400
    check_body("seq 3 APPROVE 600", results[3], decision="APPROVE", balance_after=600)
    check_body("waiting seq 4 APPROVE 400", results[0], decision="APPROVE", balance_after=400)
    check("duplicate of a waiting seq -> same answer", results[1][:2] == results[0][:2],
          f"{results[1][:2]} vs {results[0][:2]}")
    check_body("mismatch while waiting -> 409 PAYLOAD_MISMATCH", results[2], 409,
               error="PAYLOAD_MISMATCH")
    # Duplicates debited nothing extra: exactly 400 is left, so 400 is approved down to 0.
    check_body("ledger not double-debited: 400 left (seq 5 of 400 -> 0)",
               post(transfer(s, 5, 5, 400)), decision="APPROVE", balance_after=0)


def scenario_validation():
    s = sid("valid")
    check_ack("SESSION_START", post(start(s, [("A-1", "C-1", 1000)])))
    good = transfer(s, 2, 2, 100)

    def variant(**changes):
        e = json.loads(json.dumps(good))
        for path, value in changes.items():
            target, keys = e, path.split("__")
            for k in keys[:-1]:
                target = target[k]
            if value is DELETE:
                del target[keys[-1]]
            else:
                target[keys[-1]] = value
        return e

    cases = [  # Problem Statement 8.4
        ("not JSON", b"{this is not json", "MALFORMED_JSON"),
        ("JSON but not an object", b"[1, 2, 3]", "MALFORMED_JSON"),
        ("counterparty absent", variant(counterparty=DELETE), "MISSING_FIELD"),
        ("customer.segment null", variant(customer__segment=None), "MISSING_FIELD"),
        ("amount 0", variant(amount=0), "INVALID_FIELD"),
        ("amount \"100\" (string)", variant(amount="100"), "INVALID_FIELD"),
        ("amount true (bool)", variant(amount=True), "INVALID_FIELD"),
        ("timestamp with Z", variant(ts="2026-12-10T22:02:00Z"), "INVALID_FIELD"),
        ("unknown rail", variant(rail="SWIFT"), "INVALID_FIELD"),
        ("unknown type", variant(type="WIRE"), "UNKNOWN_TYPE"),
        ("session never started", variant(session_id=sid("nostart")), "UNKNOWN_SESSION"),
        ("unknown account_id", variant(account_id="A-999"), "UNKNOWN_ACCOUNT"),
        ("INTERNAL payee not in config", variant(rail="INTERNAL", counterparty__account_id="A-999"),
         "UNKNOWN_ACCOUNT"),
    ]
    for name, body, code in cases:
        check_body(f"{name} -> 400 {code}", post(body), 400, error=code)
    # Invalid events changed nothing and did not take seq 2's turn.
    check_body("valid seq 2 afterwards -> APPROVE 900", post(good), decision="APPROVE",
               reason_codes=["NONE"], balance_after=900)


DELETE = object()


def scenario_isolation():
    x, y = sid("isoX"), sid("isoY")
    r = concurrent([(0, start(x, [("A-1", "C-1", 1000)])), (0, start(y, [("A-1", "C-1", 5000)]))])
    check_ack("night X started", r[0])
    check_ack("night Y started", r[1])
    jobs = [(0, transfer(x, seq, seq, 100)) for seq in (2, 3, 4)] + \
           [(0, transfer(y, seq, seq, 700)) for seq in (2, 3)]
    r = concurrent(jobs)
    # X: 1000 -> 900, 800, 700. Y: 5000 -> 4300, 3600. Same ids, separate nights.
    for (_, e), res, exp in zip(jobs, r, [900, 800, 700, 4300, 3600]):
        night = "X" if e["session_id"] == x else "Y"
        check_body(f"night {night} seq {e['seq']} balance {exp}", res, decision="APPROVE",
                   balance_after=exp)


def scenario_rules():
    s = sid("rules")
    rules = {"version": "LIVE-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
        {"id": "R-FRZ", "priority": 10, "enabled": True,
         "text": "If it's a transfer to a payee this customer has never paid before and the payee's "
                 "bank is \"Shadow Bank\", decline it as mule activity, freeze the account, and "
                 "don't check any further rules."},
        {"id": "R-HOLD", "priority": 20, "enabled": True,
         "text": "If the amount is 5000 Taka or more and this account has made 5 or less outgoing "
                 "payments (transfers, MFS cash-outs, card payments or bill payments) in the 30 "
                 "minutes before this one, hold it for the analysts as a social engineering scam, "
                 "and keep checking the rest."},
    ]}
    # Expected compilation (Rule Language 1.7):
    #  R-FRZ : all[counterparty.is_new eq true, event.counterparty.bank eq "Shadow Bank"]
    #          -> DECLINE MULE_ACTIVITY, freeze, stop
    #  R-HOLD: all[event.amount gte 5000, f.out_count_30m lte 5]
    #          -> HOLD SOCIAL_ENGINEERING_SCAM, continue
    # facts on every rule-engine event: counterparty.is_new and f.out_count_30m
    res = post(start(s, [("A-1", "C-1", 100000), ("A-2", "C-2", 10000)], rules, cap=1))
    check_ack(f"SESSION_START with 2 English rules compiled ({res[2]:.1f}s)", res)
    if res[0] == 422:
        print("  !! the server could not compile the rules; the checks below will fail")

    # seq 2, 22:01, 6000 to a known payee: R-HOLD -> HOLD; capacity hour 22: 0 of 1 used.
    # Available 100000 - 6000 reserved = 94000.
    check_body("seq 2 HOLD by R-HOLD", post(transfer(s, 2, 1, 6000, payee="X-1")),
               decision="HOLD", reason_codes=["SOCIAL_ENGINEERING_SCAM"], matched_rules=["R-HOLD"],
               actions=[], balance_after=94000,
               facts_={"counterparty.is_new": False, "f.out_count_30m": 0})
    # seq 3, 22:02, 7000: R-HOLD again, but hour 22 capacity (1) is used -> APPROVE (10.3).
    # 94000 - 7000 = 87000. out_count_30m: seq 2 is 1 min before -> 1.
    check_body("seq 3 second HOLD same hour -> APPROVE HOLD_CAPACITY_EXCEEDED",
               post(transfer(s, 3, 2, 7000, payee="X-2")), decision="APPROVE",
               reason_codes=["HOLD_CAPACITY_EXCEEDED"], matched_rules=["R-HOLD"], actions=[],
               balance_after=87000, facts_={"counterparty.is_new": False, "f.out_count_30m": 1})
    # seq 4, 23:05, 8000: new Dhaka hour -> capacity again -> HOLD. 87000 - 8000 = 79000.
    # out_count_30m: window [22:35, 23:05]; seqs 2, 3 were at 22:01/22:02 -> 0.
    check_body("seq 4 HOLD in the next hour", post(transfer(s, 4, 65, 8000, payee="X-3")),
               decision="HOLD", reason_codes=["SOCIAL_ENGINEERING_SCAM"], matched_rules=["R-HOLD"],
               balance_after=79000, facts_={"counterparty.is_new": False, "f.out_count_30m": 0})
    # seq 5 LEGIT on seq 2: captured, available unchanged (79000). seq 6 FRAUD on seq 4: +8000.
    check_ack("seq 5 verdict LEGIT on seq 2", post(event(s, 5, 66, "ANALYST_VERDICT", ref_seq=2,
                                                          verdict="LEGIT")))
    check_ack("seq 6 verdict FRAUD on seq 4", post(event(s, 6, 67, "ANALYST_VERDICT", ref_seq=4,
                                                          verdict="FRAUD")))
    # seq 7, 23:08, INTERNAL 1000 to A-2: no rule -> APPROVE. 79000 + 8000 - 1000 = 86000.
    # out_count_30m: seq 4 at 23:05 is in [22:38, 23:08] -> 1 (verdicts are not payments).
    check_body("seq 7 INTERNAL transfer APPROVE (verdict effects: 86000)",
               post(transfer(s, 7, 68, 1000, payee="A-2", bank="Byte City Bank", rail="INTERNAL",
                             first_seen="2026-09-01")),
               decision="APPROVE", reason_codes=["NONE"], matched_rules=[], actions=[],
               balance_after=86000, facts_={"counterparty.is_new": False, "f.out_count_30m": 1})
    # seq 8: A-2 pays 100. A-2 had 10000 + 1000 received = 11000 - 100 = 10900.
    check_body("seq 8 receiver A-2 was credited (10900)",
               post(transfer(s, 8, 69, 100, account="A-2", cid="C-2", payee="X-9")),
               decision="APPROVE", balance_after=10900,
               facts_={"counterparty.is_new": False, "f.out_count_30m": 0})
    # seq 9, 23:10, new payee at "Shadow Bank": R-FRZ -> DECLINE + FREEZE, stop (R-HOLD not
    # evaluated). Balance unchanged 86000. out_count_30m: seqs 4 (23:05) and 7 (23:08) -> 2.
    check_body("seq 9 DECLINE + FREEZE by R-FRZ",
               post(transfer(s, 9, 70, 2000, payee="X-66", bank="Shadow Bank", first_seen=None)),
               decision="DECLINE", reason_codes=["MULE_ACTIVITY"], matched_rules=["R-FRZ"],
               actions=[{"type": "FREEZE", "account_id": "A-1"}], balance_after=86000,
               facts_={"counterparty.is_new": True, "f.out_count_30m": 2})
    # seq 10: any later money-out from A-1 -> step 2 DECLINE ACCOUNT_FROZEN, no rules.
    check_body("seq 10 later money-out -> DECLINE ACCOUNT_FROZEN",
               post(transfer(s, 10, 71, 100, payee="X-1")), decision="DECLINE",
               reason_codes=["ACCOUNT_FROZEN"], matched_rules=[], actions=[], balance_after=86000)
    # seq 11: money in is always credited, even into a frozen account: 86000 + 50000.
    check_body("seq 11 SALARY_CREDIT into frozen account -> 136000",
               post(event(s, 11, 72, "SALARY_CREDIT", customer=customer(), account_id="A-1",
                          amount=50000, source="Employer")),
               decision="APPROVE", reason_codes=["NONE"], balance_after=136000)
    # seq 12: verdict on seq 3 (not a HOLD) has no money effect (10.4).
    check_ack("seq 12 verdict LEGIT on a non-HOLD", post(event(s, 12, 73, "ANALYST_VERDICT",
                                                               ref_seq=3, verdict="LEGIT")))
    check_body("seq 13 MFS cash-out frozen, balance still 136000",
               post(event(s, 13, 74, "MFS_CASHOUT", customer=customer(), account_id="A-1",
                          amount=100, agent_id="AG-1", geo="Dhaka")),
               decision="DECLINE", reason_codes=["ACCOUNT_FROZEN"], balance_after=136000)
    check_ack("seq 14 SESSION_END", post(event(s, 14, 75, "SESSION_END")))


def scenario_rules_update_burst():
    s = sid("burst")
    check_ack("SESSION_START (no rules)", post(start(s, [("A-1", "C-1", 100000)])))
    # A unique quoted value per run, so the server cannot answer from its compile cache.
    update = event(s, 2, 2, "RULES_UPDATE", rules={
        "version": "LIVE-2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
            {"id": "R-NEW", "priority": 1, "enabled": True,
             "text": f"If the amount is more than 1000 Taka and the payee's name is something other "
                     f"than \"nobody-{RUN}\", decline it as a social engineering scam and don't "
                     f"check any further rules."}]})
    # Expected: all[event.amount gt 1000, event.counterparty.name neq "nobody-<run>"]
    # Burst: seqs 3..12 sent 50 ms after the update; odd seqs 2000 (declined), even 500.
    jobs = [(0, update)] + [(0.05, transfer(s, seq, seq, 2000 if seq % 2 else 500))
                            for seq in range(3, 13)]
    started = time.monotonic()
    results = concurrent(jobs)
    took = time.monotonic() - started
    check_ack(f"RULES_UPDATE compiled ({results[0][2]:.1f}s)", results[0])
    balance = 100000
    for (_, e), res in zip(jobs[1:], results[1:]):
        if e["amount"] > 1000:
            check_body(f"seq {e['seq']} 2000 -> DECLINE by new rule", res, decision="DECLINE",
                       reason_codes=["SOCIAL_ENGINEERING_SCAM"], matched_rules=["R-NEW"],
                       actions=[], balance_after=balance)
        else:
            balance -= 500
            check_body(f"seq {e['seq']} 500 -> APPROVE", res, decision="APPROVE",
                       reason_codes=["NONE"], matched_rules=[], balance_after=balance)
    check("all 11 answered under 8 s", all(r[2] < LIMIT_S for r in results),
          f"max {max(r[2] for r in results):.2f}s")
    print(f"  (burst wall time {took:.2f}s)")


SCENARIOS = [
    ("1. Concurrency: 30 transfers at once", scenario_concurrency),
    ("2. Out-of-order + gap + late copy", scenario_out_of_order),
    ("3. Idempotency", scenario_idempotency),
    ("4. Validation", scenario_validation),
    ("5. Isolation", scenario_isolation),
    ("6. Rules night: HOLD, capacity, FREEZE, verdicts, INTERNAL, facts", scenario_rules),
    ("7. RULES_UPDATE + burst of 10", scenario_rules_update_burst),
]


def main():
    global BASE_URL
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    BASE_URL = sys.argv[1].rstrip("/")
    print(f"Target {BASE_URL}  run {RUN}")
    status, body, seconds = None, None, 0
    try:
        with urllib.request.urlopen(BASE_URL + "/health", timeout=90) as r:
            status, body = r.status, json.loads(r.read())
    except Exception as e:
        body = repr(e)
    print(f"GET /health -> {status} {body}\n")
    if status != 200:
        sys.exit(1)

    timings = []
    for title, fn in SCENARIOS:
        print(f"== {title}")
        before_pass, before_fail, n_lat = PASSED[0], FAILED[0], len(LATENCIES)
        started = time.monotonic()
        try:
            fn()
        except Exception as e:
            FAILED[0] += 1
            print(f"  FAIL  scenario crashed: {type(e).__name__}: {e}")
        took = time.monotonic() - started
        slow = [x for x in LATENCIES[n_lat:] if x >= LIMIT_S]
        if slow:
            FAILED[0] += 1
            print(f"  FAIL  {len(slow)} request(s) took 8 s or more")
        timings.append((title, took, PASSED[0] - before_pass, FAILED[0] - before_fail))
        print(f"  -- {took:.2f}s\n")

    print("== Summary")
    for title, took, p, f in timings:
        print(f"  {title:<70} {p:>3} pass {f:>3} fail  {took:6.2f}s")
    total = PASSED[0] + FAILED[0]
    print(f"\nScore: {PASSED[0]}/{total} checks passed ({100.0 * PASSED[0] / max(total, 1):.1f}%)"
          f"   slowest request {max(LATENCIES):.2f}s")
    sys.exit(0 if FAILED[0] == 0 else 1)


if __name__ == "__main__":
    main()