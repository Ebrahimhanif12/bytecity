"""Replay a Night Watch night file against a running service and score it.

Usage:  python replay.py BASE_URL Night_Watch_Night_0.json
        python replay.py http://localhost:8000 Night_Watch_Night_0.json

- Deliveries are sent in file order. A "seq" delivery is sent alone and we wait
  for its answer. Consecutive deliveries of the same "ooo" block are sent
  concurrently, in the order given by waves[block].order, a few ms apart.
- Every session_id gets a fresh suffix per run, so reruns never collide.
- Each graded field is compared: HTTP status, error, decision, reason_codes,
  matched_rules, actions, balance_after, and every key of the expected facts.

Standard library only (no pip install needed).
"""
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

STAGGER_S = 0.03  # the grader staggers out-of-order waves by at most 100 ms
TIMEOUT_S = 10
GRADED_FIELDS = ["error", "decision", "reason_codes", "matched_rules", "actions", "balance_after"]


def post(base_url: str, event):
    """POST one event. Returns (status, body); status is None if no HTTP answer."""
    data = event.encode() if isinstance(event, str) else json.dumps(event).encode()
    request = urllib.request.Request(base_url.rstrip("/") + "/decide", data=data,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw.decode(errors="replace")


def rewrite_session(event, suffix: str):
    """Give the event a fresh session_id (same suffix for the whole run)."""
    if isinstance(event, dict) and isinstance(event.get("session_id"), str):
        event = dict(event)
        event["session_id"] = event["session_id"] + suffix
    return event


def same(a, b) -> bool:
    """Strict JSON equality: true != 1, 1 != 1.0."""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def compare(delivery, status, body):
    """Returns (checks, failures). Each failure is a readable diff line."""
    expected_status, expected_body = delivery["status"], delivery.get("body") or {}
    checks, failures = 1, []
    if status != expected_status:
        failures.append(f"status: expected {expected_status}, got {status}")
    got = body if isinstance(body, dict) else {}
    for field in GRADED_FIELDS:
        if field in expected_body:
            checks += 1
            if not same(expected_body[field], got.get(field)):
                failures.append(f"{field}: expected {json.dumps(expected_body[field])}, "
                                f"got {json.dumps(got.get(field))}")
    expected_facts = expected_body.get("facts") or {}
    got_facts = got.get("facts") if isinstance(got.get("facts"), dict) else {}
    for key, value in expected_facts.items():
        checks += 1
        if not same(value, got_facts.get(key)):
            failures.append(f"facts.{key}: expected {json.dumps(value)}, "
                            f"got {json.dumps(got_facts.get(key))}")
    return checks, failures


def group_deliveries(night):
    """Split deliveries into steps: a single "seq" delivery, or a whole ooo block in send order."""
    deliveries, waves = night["deliveries"], night.get("waves", [])
    steps, i = [], 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave") != "ooo":
            steps.append([d])
            i += 1
            continue
        block = d.get("block")
        group = []
        while (i < len(deliveries) and deliveries[i].get("wave") == "ooo"
               and deliveries[i].get("block") == block):
            group.append(deliveries[i])
            i += 1
        steps.append(order_block(group, waves, block))
    return steps


def order_block(group, waves, block):
    """Order a block's deliveries by waves[block].order (a list of seqs, may repeat)."""
    try:
        order = waves[block]["order"]
    except (IndexError, KeyError, TypeError):
        return group
    by_seq = {}
    for d in group:
        seq = d["event"].get("seq") if isinstance(d["event"], dict) else None
        by_seq.setdefault(seq, []).append(d)
    ordered = []
    for seq in order:
        if by_seq.get(seq):
            ordered.append(by_seq[seq].pop(0))
    leftovers = [d for lst in by_seq.values() for d in lst]
    return ordered + leftovers


def send_step(base_url, step, suffix):
    """Send one step. Returns [(delivery, status, body, seconds)] in send order."""
    results = [None] * len(step)

    def worker(index, delivery):
        start = time.monotonic()
        status, body = post(base_url, rewrite_session(delivery["event"], suffix))
        results[index] = (delivery, status, body, time.monotonic() - start)

    if len(step) == 1:
        worker(0, step[0])
        return results
    threads = []
    for index, delivery in enumerate(step):
        t = threading.Thread(target=worker, args=(index, delivery))
        t.start()
        threads.append(t)
        time.sleep(STAGGER_S)
    for t in threads:
        t.join()
    return results


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    base_url, path = sys.argv[1], sys.argv[2]
    with open(path, encoding="utf-8") as f:
        night = json.load(f)

    suffix = "-r" + uuid.uuid4().hex[:8]
    print(f"Night {night.get('night')}  path={night.get('path')}  session suffix {suffix}\n")

    total_checks = passed_checks = 0
    total_deliveries = passed_deliveries = 0
    for step in group_deliveries(night):
        label = "OOO" if len(step) > 1 or step[0].get("wave") == "ooo" else "SEQ"
        for delivery, status, body, seconds in send_step(base_url, step, suffix):
            checks, failures = compare(delivery, status, body)
            total_checks += checks
            passed_checks += checks - len(failures)
            total_deliveries += 1
            event = delivery["event"]
            seq = event.get("seq") if isinstance(event, dict) else "?"
            kind = event.get("type") if isinstance(event, dict) else "(raw)"
            if failures:
                print(f"FAIL  [{label}] seq={seq} {kind}  ({seconds:.2f}s)")
                for line in failures:
                    print(f"        {line}")
            else:
                passed_deliveries += 1
                print(f"PASS  [{label}] seq={seq} {kind}  ({seconds:.2f}s)")

    print(f"\nDeliveries: {passed_deliveries}/{total_deliveries} passed")
    percent = 100.0 * passed_checks / total_checks if total_checks else 0.0
    print(f"Checks:     {passed_checks}/{total_checks} passed ({percent:.1f}%)")


if __name__ == "__main__":
    main()
