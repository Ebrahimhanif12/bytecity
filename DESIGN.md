# Night Watch: Design Notes

## 1. Phase plan

| Phase | Goal | Delivered |
|---|---|---|
| **P1: Core pipeline** | A correct, ordered, idempotent bank, with no rules yet | `main.py`: validation (§8.4), per-session seq ordering with gap timer, idempotency store. `engine.py`: accounts, money pipeline §10.2 steps 1–7, hold capacity, freeze, verdicts, history. `rules.combine()`. Stubs for rules, features and compiler. `replay.py`. |
| **P2: Evaluator and features** | Run compiled rules exactly | `rules.py`: `all`/`any`/`not` and strict operators (Rule Language §1.3–1.4). `features.py`: every event field, built-in fact and `f.*` feature, plus the `facts` output. `test_night0.py` (§1.7 compiled rules as a test fixture) and `test_rules_features.py`. |
| **P3: Compiler** | English text to compiled rule, live | `compiler.py`: outcome by regex, condition by gpt-4.1, validator, cache, in-flight sharing, parallel compile, 6 s deadline, 422 path. Queue-safe compile in `main.py`. `test_compiler.py`. Follow-up fix: the window check and a correction retry for invalid node structure. |
| **P4: Live tests** | Prove behaviour on the deployed service | `live_test.py`: 7 scenarios, 75 checks, standard library only. Organizer clarification applied to `combine()` (reasons only from the winning decision). |
| **P5: Docs** | Explain it | README, this document, video script. |

Each phase kept the earlier phases' tests passing.

## 2. Key design decisions

**One process, in-memory state, a per-session `asyncio.Lock`.** A night is small and short-lived, and the spec requires nothing to carry over between nights. A single uvicorn process with a dict of sessions is the simplest way to get the ordering and the ledger exactly right. All money logic (`Night.process`) is synchronous and runs under the session lock, so there are no partial updates: thirty simultaneous withdrawals become thirty sequential steps in seq order. Separate sessions never share state, and each has its own lock.

**Strict seq order, with a pending map and futures.** Every valid event gets a pending entry and an `asyncio.Future`. Its HTTP request awaits the future. `_drain()` processes `next_seq` whenever it is ready and resolves the future. This makes "answer in the HTTP response" and "process in order" the same mechanism.

**Gap timer.** Whenever some event is waiting behind a missing seq, a timer of `gap_timeout_ms` runs for the *first truly missing* seq. When it fires, that seq is given up (never processed, a late copy gets STALE_SEQ) and draining continues. If several seqs are missing, each gets a fresh timer when it becomes the blocking gap. A seq whose ruleset is compiling is not "missing", so a lost event right after a RULES_UPDATE is timed while the compile runs. That keeps compile time plus gap time inside 8 s. A safety net at 7 s gives up remaining gaps (and fails a still-running compile) so that no request ever times out.

**Queue-safe compile.** A SESSION_START or RULES_UPDATE is registered in the pending map *immediately*, marked "compiling". The compile runs as a separate asyncio task outside the lock, and on completion marks the entry ready and drains. Draining stops at a not-ready entry. The engine stays synchronous and receives the already-compiled ruleset (or `None` for 422). Compiling never blocks other nights, and a slow API can't put events out of order.

**Duplicate comparison excludes `received_at`.** `received_at` is network arrival time and is the only field that legitimately differs between copies (organizer clarification 3). We compare canonical JSON (sorted keys) of the payload without it. A matching duplicate gets the exact stored status and body, including stored 422s and the answer from before any rule change.

**Combining several matched rules.** The spec text doesn't say how to combine them, and the organizers clarified it: the decision is the strictest (DECLINE > HOLD > APPROVE); `reason_codes` come only from matched rules whose decision equals the winner, in evaluation order, with duplicates removed and `NONE` dropped unless alone; `matched_rules` lists all matched rules. Freeze is applied if any matched DECLINE rule says freeze and the final decision is DECLINE (§10.2 step 6). Stop rules end evaluation only when they match.

**Outcome by regex, condition by LLM.** The outcome words are fixed by the Rule Language table, so a regex reads them perfectly and costs nothing. Quoted values are removed first, so a memo like `"please hold"` can't change the decision. Conditions vary freely in wording, so the LLM translates those. A deterministic validator checks its output.

**Window check against model substitution.** In testing, gpt-4.1 translated "failed logins in the 15 minutes before" into `f.failed_logins_20m` (the nearest defined window) instead of `"undefined"`. The desk always says numbers exactly, so we now keep a windowed feature only if the text contains "N minute(s)" for its own N, not followed by "ago". Otherwise the fact becomes `"undefined"`. The prompt also says never to round a window or threshold.

**Correction retry.** If the model returns a structurally invalid node (e.g. `{"any": [], "all": []}`), the retry sends its previous answer back with the exact error and asks for a fix. We retry once, only if time allows, before answering 422.

**Cache and in-flight sharing.** Hidden nights reuse rule texts, and several nights run at once. The cache is keyed by exact text, and an in-flight map lets concurrent identical texts share one API call. Failed texts are not cached, so a later night tries again.

## 3. Spec interpretations and assumptions (all phases)

**Validation (§7, §8.4)**
1. `counterparty.first_seen` must be present (§7.6: "the key itself is required"); `null` is allowed. Absent gives MISSING_FIELD.
2. `memo` may be absent or null; any other type gives INVALID_FIELD.
3. Negative `account_age_days`, `last_active_days`, `avg_monthly_out`, `balance`, `hold_capacity_per_hour` and `gap_timeout_ms`, and `seq < 1`, are INVALID_FIELD. `ref_seq` is only type-checked, because verdicts may name events that never existed (§10.4).
4. Booleans are never accepted as integers. Timestamps must match `YYYY-MM-DDTHH:MM:SS+06:00` exactly and be real dates.
5. Rulesets are not validated beyond being objects (Rule Language §1.1). A structurally broken ruleset gives 422.
6. Unknown extra fields are ignored for validation but are part of the duplicate comparison.

**Ordering and idempotency**

7. Each missing seq gets its own fresh gap timer when it becomes the blocking gap.
8. A second SESSION_START in an existing night (new seq) is ACKed with no effect.
9. 422 events take their seq's turn and enter history. No feature counts them.
10. Sessions are never evicted, so a late duplicate can always be answered.

**Money and verdicts**

11. A FRAUD verdict marks a payee only if the referenced transfer was already processed. A given-up or future transfer marks nothing.
12. Money events that never reach the rule engine (money in, frozen, insufficient funds) omit `facts`.
13. The hold-capacity hour is the Dhaka hour of the event's `ts`.

**Facts and features**

14. `event.*` facts are limited to the paths listed in the keyword table; other fields (`event.ts`, `event.session_id`, extra fields) are missing (Rule Language §1.5: anything the table doesn't define counts as missing).
15. `f.dev_big_60m` counts MFS cash-outs by `device_id`, but cash-outs carry no `device_id`. Read literally, past cash-outs never count, and on a cash-out the feature is missing.
16. `f.cust_amt_60m` includes logins, but they have no amount, so only transfers add to it.
17. In distinct counts, a counted event with no value in the counted field adds nothing.
18. `txn.geo_is_home` exists only on TRANSFER and MFS_CASHOUT (the money-out events with a `geo`).
19. `counterparty.first_seen_days` is returned as computed, even if negative.
20. "Last" features (`f.last_memo`, `f.last_out_memo`, `f.last_reset_method`, `f.new_device`) use the latest qualifying event. If it has no value, the feature is missing, with no fallback to older events.

**Compiler**

21. Anything the keyword table doesn't define (including windows not listed) compiles to the fact `"undefined"`, which is always missing.
22. A `{N}` window must appear in the text as "N minute(s)" (not "N minutes ago"). If the desk ever omitted the word "minutes", a correct translation would be turned into `"undefined"`.
23. When two features differ only in whether the current event counts, the text is expected to say which. When only one exists for that window, it is used.
24. Nesting limit: 5 group levels plus the leaf. A group with a single child is unwrapped (same meaning, same facts).
25. Disabled rules are never compiled, so they can't cause a 422.
26. Compile deadline is 6 s per ruleset. Any rule failing in that time fails the whole ruleset (422), as §1.8 requires.

## 4. Known limitations

- **In-memory state.** A restart of the service (deploy, crash, free-tier recycling) loses every running night. A replacement process starts empty.
- **Single process.** No horizontal scaling. Fine for the stated load (several nights, bursts of about 30), not beyond it.
- **LLM dependency.** Correct conditions depend on gpt-4.1 at temperature 0. It is not guaranteed to be deterministic, and an API outage or a call slower than 6 s gives a 422 for that ruleset. The cache only helps with texts seen before.
- **Window check is a heuristic** (assumption 22).
- **Cold starts on free hosting** can slow the first requests after idle. The grader waits 90 s for `/health` only before the first night.
- **Memory grows** with every night, since sessions are never evicted. This is acceptable for a 48-hour evaluation window.
- Events sent before a night's SESSION_START is acknowledged would see an empty account list. The grader always waits for that ACK.
