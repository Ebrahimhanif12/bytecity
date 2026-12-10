# Night Watch: Byte City Bank's real-time rule engine
**Team:** Continuum by  Ebrahim Hanif, Farhan Azad, 

RUET CSE Fest 2K27 · Byte City AI Hackathon · Mission 01 (online preliminary)

Night Watch is an HTTP service that enforces Byte City Bank's fraud rules in real time. The grader streams simulated banking nights to it. For every event it returns one decision synchronously: APPROVE, HOLD, DECLINE or ACK, with reason codes, matched rules, actions, balance and facts. Each night's rules arrive as spoken English and can be replaced mid-night. We translate them into exact rules: an LLM translates the conditions, and regular expressions read the outcome. Night Watch keeps every balance, hold and freeze correct while events arrive late, twice, out of order or never.

**Live base URL:** https://bytecity.onrender.com
- `GET /health` returns `{"status":"ok"}`
- `POST /decide` takes one event and returns one decision

## Tech stack

- Python 3.11+, FastAPI, uvicorn (one process, `async` handlers, in-memory state)
- httpx (plain HTTP calls to the OpenAI Chat Completions API; no SDK)
- OpenAI **gpt-4.1**, only for translating rule conditions from English into JSON
- Everything else (ordering, ledger, features, operators, outcome parsing) is deterministic Python

## Architecture

| File | Role |
|---|---|
| `main.py` | HTTP layer. Validates every request (Problem Statement §8.4) and keeps one `Session` per `session_id`. The session holds the seq-ordering queue, the gap timer, the stored answers for idempotency, and a per-session `asyncio.Lock`. It starts the ruleset compile for SESSION_START and RULES_UPDATE. |
| `engine.py` | The bank of one night: accounts, available balances, holds, the hold capacity per Dhaka hour, freezes, confirmed-fraud payees and the event history. `Night.process()` runs the money pipeline (§10.2 steps 1–7) and the analyst verdicts (§10.4). It is synchronous, so each event is applied in one step. |
| `rules.py` | Evaluates compiled rules (Rule Language §1.3–1.4): `all`/`any`/`not`, strict JSON-typed operators, stop rules. `combine()` picks the strictest decision. |
| `features.py` | Every event field, built-in fact and `f.*` feature in the keyword table, computed from the night's history with exact window, key and current-event rules. It also builds the `facts` output. |
| `compiler.py` | Turns English rule texts into compiled rules: outcome by regex, condition by gpt-4.1, then validation, a window check and a cache. All rules of a ruleset compile in parallel. |
| `replay.py`, `live_test.py` | Test clients: replay a night file, or run 7 live scenarios against a deployed server. |

## How it works

**Ordering and gap timeout.** Each session processes events strictly in `seq` order. A valid event whose turn hasn't come waits in a pending map, and its HTTP request stays open. When a later seq is waiting and an earlier one is missing, a timer of `config.gap_timeout_ms` (1500 ms) starts. When it expires, the missing seq is given up: it never enters history, and a late copy gets `409 STALE_SEQ`. Draining then continues. A safety net at 7 s makes sure every request answers within the 8 s limit.

**Idempotency.** Every answer (200, 422) is stored under its seq. A duplicate is compared as canonical JSON with `received_at` excluded, so a copy that differs only in arrival time gets the exact stored status and body, even if the rules changed since. The same seq with a different payload gets `409 PAYLOAD_MISMATCH`. A duplicate of a seq that is still waiting shares the original's answer. Invalid events (400) are never stored and don't take their seq's turn.

**Money pipeline (§10.2).**
1. Money in is credited and approved, even into a frozen account.
2. A frozen account gives `DECLINE ACCOUNT_FROZEN`.
3. An available balance below the amount gives `DECLINE INSUFFICIENT_FUNDS`.
4. The rule engine runs.
5. A HOLD beyond the hour's capacity becomes `APPROVE HOLD_CAPACITY_EXCEEDED`.
6. A final DECLINE whose matched DECLINE rule says freeze adds the FREEZE action and freezes the account.
7. The money effect is applied: APPROVE debits, HOLD reserves, an approved INTERNAL transfer credits the receiver immediately.

Verdicts: FRAUD releases an open hold, and LEGIT captures it (crediting the INTERNAL receiver). A FRAUD verdict on a transfer also marks its payee as confirmed fraud.

**Combining matched rules** (organizer clarification): the decision is the strictest of the matched rules (DECLINE > HOLD > APPROVE). `reason_codes` come only from matched rules with that winning decision, in evaluation order, with duplicates removed and `NONE` dropped unless it is the only one. `matched_rules` lists every matched rule.

**Features and facts.** History is every valid, non-duplicate, processed event in seq order. Windows are `[t−W, t]` on `ts`. The current event counts only where the keyword table says so. A missing key means a missing feature. Distinct counts treat values of different JSON types as different. The response's `facts` holds every built-in fact and feature read by an enabled rule of the live ruleset, with `null` when missing. `event.*` fields and unknown names are never output.

**English to rule compiler.**
1. **Outcome by regex.** Decision, reason, freeze and stop are read with fixed regexes after removing quoted values, because the desk always uses the same outcome words. Only if a part is ambiguous is the LLM asked for it.
2. **Condition by gpt-4.1.** The system prompt holds the full keyword table, the operators, every §1.7 speaking convention and the Night 0 texts as few-shot examples. The call uses temperature 0 and JSON mode. If the model rejects a parameter, it is dropped and the call retried.
3. **Validation.** Only known operators are allowed, one group key per node, and at most 5 levels of nesting. Unknown fact names become `"undefined"`, which always evaluates as missing. A model answer with an invalid structure is retried once with an explicit correction message.
4. **Window check.** A windowed feature (e.g. `f.failed_logins_20m`) is kept only if the text names that window ("20 minutes"). Otherwise it becomes `"undefined"`, so the model can't snap an undefined window to a nearby one.
5. **Cache and in-flight sharing.** Results are cached by rule text, and concurrent nights with the same text share one API call. All rules compile in parallel within a 6 s deadline.
6. **Queue-safe.** While a ruleset compiles, its event already holds its seq place, so it is never given up. On failure the answer is `422 COMPILATION_FAILED`, handled as Rule Language §1.8 requires.

## Run locally

```bash
pip install -r requirements.txt
export OPENAI_API_KEY=sk-...
export OPENAI_MODEL=gpt-4.1
uvicorn main:app --host 0.0.0.0 --port 8000
```
Deployment start command: `uvicorn main:app --host 0.0.0.0 --port $PORT`

## Test

```bash
python test_rules_features.py                          # evaluator + every fact/feature (21 tests)
python test_night0.py Night_Watch_Night_0.json         # Night 0 through the engine, fixture rules
python test_compiler.py Night_Watch_Night_0.json       # outcome regex, validators, window check, LLM texts
python test_compiler.py --offline                      # same, without the API
python replay.py https://bytecity.onrender.com Night_Watch_Night_0.json
python live_test.py https://bytecity.onrender.com
```

**Our results**

| Test | Result |
|---|---|
| Night 0 replay against the live service | **40/40** checks |
| `live_test.py` against the live service (concurrency, gap, idempotency, validation, isolation, rules night, rules update + burst) | **75/75** checks |
| `test_compiler.py` with gpt-4.1 (3 Night 0 texts + 16 synthetic texts covering every §1.7 convention) | **19/19** texts |
| `test_rules_features.py` | 21/21 tests 
| `test_compiler_extra.py` with gpt-4.1 (20 more texts: other features, include-current vs not, Bangla memo, all reason codes) | **20/20** texts ||



## Assumptions

The main spec interpretations are listed here; the full list with reasons is in [docs/DESIGN.md](docs/DESIGN.md).
- The compiler uses `"undefined"` (always missing) for anything the keyword table doesn't define, including windows that aren't listed.
- `counterparty.first_seen` must be present (it may be null). Negative counts, balances and capacities are `INVALID_FIELD`.
- `event.*` facts are limited to the paths in the keyword table.
- Duplicates are compared on the whole payload except `received_at`.
- State is in memory, in a single process.

## AI tools used

- **Claude (claude.ai):**  code generation, the test suites and this documentation.
- **OpenAI gpt-4.1:** at runtime, only to translate rule conditions from English into JSON. Outcomes, validation and all decisions are deterministic code.

## Credits

[FastAPI](https://fastapi.tiangolo.com/), [uvicorn](https://www.uvicorn.org/), [httpx](https://www.python-httpx.org/) and the [OpenAI API](https://platform.openai.com/).
