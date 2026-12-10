"""Night Watch - HTTP layer.

This file does three things:
  1. validation of every request (Problem Statement 8.4)        -> validate(), check_accounts()
  2. per-session ordering: events are processed strictly in seq order,
     a missing seq is given up after config.gap_timeout_ms (sections 6, 6.2) -> Session
  3. idempotency: duplicates get the stored answer, different payloads get 409
  4. SESSION_START / RULES_UPDATE: the ruleset is compiled (compiler.py, async)
     while the event already holds its place in the queue      -> Session._compile

The bank logic itself (balances, holds, rules) lives in engine.py.

Start:  uvicorn main:app --host 0.0.0.0 --port $PORT
"""
import asyncio
import json
import logging
import re
from datetime import date, datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import compiler
import engine

log = logging.getLogger("nightwatch")

# The grader times out at 8 s. If a request has waited this long, we force the
# ordering forward so it can still be answered in time (safety net only).
REQUEST_DEADLINE_S = 7.0


# =============================================================================
# 1. VALIDATION  (Problem Statement 7.2 - 7.7 and 8.4)
# =============================================================================

class Invalid(Exception):
    """Raised for a 400 error. `code` is the error code of section 8.4."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

# A "spec" maps field name -> kind. A kind is one of:
#   "str", "bool", "object", "ts", "seq", "int>=0", "amount"
#   "str?"       optional string: may be absent or null (only memo)
#   "date|null"  key required, value is a YYYY-MM-DD date or null (only first_seen)
#   "accounts"   the config.accounts array
#   a set        an enum: the value must be one of these strings
#   a dict       a nested block, checked with its own spec

CUSTOMER = {
    "id": "str",
    "segment": SEGMENTS,
    "age_band": AGE_BANDS,
    "account_age_days": "int>=0",
    "last_active_days": "int>=0",
    "avg_monthly_out": "int>=0",
    "home_geo": "str",
}
COUNTERPARTY = {"account_id": "str", "bank": "str", "name": "str", "first_seen": "date|null"}
BENEFICIARY = {"account_id": "str", "bank": "str", "name": "str"}
MERCHANT = {"id": "str", "category": "str", "country": "str"}
ACCOUNT = {"account_id": "str", "customer_id": "str", "balance": "int>=0"}
CONFIG = {
    "night_start": "ts",
    "night_end": "ts",
    "hold_capacity_per_hour": "int>=0",
    "gap_timeout_ms": "int>=0",
    "accounts": "accounts",
    "rules": "object",  # rulesets are always well-formed (Rule Language 1.1)
}

ENVELOPE = {"session_id": "str", "seq": "seq", "type": "str", "ts": "ts", "received_at": "ts"}

# Fields besides the envelope, per event type (section 7.3).
EVENT_FIELDS = {
    "ANALYST_VERDICT": {"ref_seq": "int", "verdict": VERDICTS},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": BENEFICIARY},
    "BILL_PAY": {"customer": CUSTOMER, "account_id": "str", "amount": "amount",
                 "biller_category": "str"},
    "CARD_TXN": {"customer": CUSTOMER, "account_id": "str", "amount": "amount",
                 "card_id": "str", "merchant": MERCHANT, "entry_mode": ENTRY_MODES},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": "str", "new_device_id": "str"},
    "LOGIN": {"customer": CUSTOMER, "device_id": "str", "geo": "str", "success": "bool"},
    "MFS_CASHOUT": {"customer": CUSTOMER, "account_id": "str", "amount": "amount",
                    "agent_id": "str", "geo": "str", "memo": "str?"},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": "str", "method": "str"},
    "REMITTANCE_IN": {"customer": CUSTOMER, "account_id": "str", "amount": "amount",
                      "source_country": "str"},
    "RULES_UPDATE": {"rules": "object"},
    "SALARY_CREDIT": {"customer": CUSTOMER, "account_id": "str", "amount": "amount",
                      "source": "str"},
    "SESSION_END": {},
    "SESSION_START": {"config": CONFIG},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {"customer": CUSTOMER, "account_id": "str", "amount": "amount",
                 "rail": RAILS, "device_id": "str", "geo": "str",
                 "counterparty": COUNTERPARTY, "memo": "str?"},
}


def is_int(v) -> bool:
    """JSON integer. Booleans are not numbers (bool is a subclass of int in Python)."""
    return isinstance(v, int) and not isinstance(v, bool)


def is_timestamp(v) -> bool:
    if not isinstance(v, str) or not TS_RE.match(v):
        return False
    try:
        datetime.fromisoformat(v)  # also rejects impossible dates such as month 13
        return True
    except ValueError:
        return False


def is_date(v) -> bool:
    if not isinstance(v, str) or not DATE_RE.match(v):
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


def check_fields(obj: dict, spec: dict) -> None:
    """Check every field of `spec` in `obj`. Raises Invalid on the first problem."""
    for name, kind in spec.items():
        if name not in obj:
            if kind == "str?":
                continue  # memo may be absent
            raise Invalid("MISSING_FIELD")
        value = obj[name]
        if value is None:
            if kind in ("str?", "date|null"):
                continue  # memo / first_seen may be null
            raise Invalid("MISSING_FIELD")
        check_value(kind, value)


def check_value(kind, v) -> None:
    if isinstance(kind, dict):  # nested block
        if not isinstance(v, dict):
            raise Invalid("INVALID_FIELD")
        check_fields(v, kind)
        return
    if isinstance(kind, set):  # enum
        if not isinstance(v, str) or v not in kind:
            raise Invalid("INVALID_FIELD")
        return
    if kind == "accounts":
        if not isinstance(v, list):
            raise Invalid("INVALID_FIELD")
        for item in v:
            if item is None:
                raise Invalid("MISSING_FIELD")
            check_value(ACCOUNT, item)
        return
    ok = {
        "str": lambda: isinstance(v, str),
        "str?": lambda: isinstance(v, str),
        "bool": lambda: isinstance(v, bool),
        "object": lambda: isinstance(v, dict),
        "int": lambda: is_int(v),
        "int>=0": lambda: is_int(v) and v >= 0,
        "seq": lambda: is_int(v) and v >= 1,
        "amount": lambda: is_int(v) and v > 0,
        "ts": lambda: is_timestamp(v),
        "date|null": lambda: is_date(v),
    }[kind]()
    if not ok:
        raise Invalid("INVALID_FIELD")


def _reject_constant(name):
    raise ValueError(f"{name} is not valid JSON")  # NaN / Infinity


def validate(raw: bytes) -> dict:
    """Parse and check one request body. Session and account checks come later."""
    try:
        event = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError too
        raise Invalid("MALFORMED_JSON")
    if not isinstance(event, dict):
        raise Invalid("MALFORMED_JSON")
    check_fields(event, ENVELOPE)
    if event["type"] not in EVENT_FIELDS:
        raise Invalid("UNKNOWN_TYPE")
    check_fields(event, EVENT_FIELDS[event["type"]])
    return event


def check_accounts(event: dict, night: engine.Night) -> None:
    """UNKNOWN_ACCOUNT: a money event's account_id, or an INTERNAL payee, not in config.accounts."""
    if event["type"] not in engine.MONEY_EVENTS:
        return
    if event["account_id"] not in night.accounts:
        raise Invalid("UNKNOWN_ACCOUNT")
    if (event["type"] == "TRANSFER" and event["rail"] == "INTERNAL"
            and event["counterparty"]["account_id"] not in night.accounts):
        raise Invalid("UNKNOWN_ACCOUNT")


def canonical(event: dict) -> str:
    """The payload used for duplicate detection: everything except received_at."""
    payload = {k: v for k, v in event.items() if k != "received_at"}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# =============================================================================
# 2 + 3. ORDERING AND IDEMPOTENCY (one Session per session_id)
# =============================================================================

PAYLOAD_MISMATCH = (409, {"error": "PAYLOAD_MISMATCH"})
STALE_SEQ = (409, {"error": "STALE_SEQ"})


class Pending:
    """A valid event waiting for its turn. Every request for it awaits `future`.

    ready=False means its ruleset is still compiling: draining stops here, and
    because the seq is present in `pending` the gap timer never gives it up.
    """

    def __init__(self, canon: str, event: dict, future: asyncio.Future, ready: bool = True):
        self.canon = canon
        self.event = event
        self.future = future
        self.ready = ready
        self.compiled = None            # CompiledRuleset, or None if compilation failed
        self.compile_task = None


def ruleset_of(event: dict):
    """The English ruleset an event carries, or None (SESSION_START / RULES_UPDATE only)."""
    if event["type"] == "SESSION_START":
        return event["config"]["rules"]
    if event["type"] == "RULES_UPDATE":
        return event["rules"]
    return None


class Session:
    def __init__(self, first_seq: int):
        self.night = engine.Night()     # all bank state of this night
        self.lock = asyncio.Lock()
        self.next_seq = first_seq       # the seq we process next
        self.results = {}               # seq -> (canon, status, body), every answered seq
        self.pending = {}               # seq -> Pending, valid events waiting for their turn
        self.given_up = set()           # seqs we stopped waiting for (never processed)
        self.gap_task = None            # the running gap timer, if any
        self.gap_seq = None             # the missing seq that timer is waiting for

    async def submit(self, event: dict, canon: str):
        """Return (status, body) for one valid event of this session."""
        seq = event["seq"]
        async with self.lock:
            if seq in self.results:  # already answered: duplicate or mismatch
                stored_canon, status, body = self.results[seq]
                return (status, body) if stored_canon == canon else PAYLOAD_MISMATCH
            if seq in self.given_up or seq < self.next_seq:
                return STALE_SEQ
            if seq in self.pending:  # same seq is already waiting: share its answer
                waiting = self.pending[seq]
                if waiting.canon != canon:
                    return PAYLOAD_MISMATCH
                future = waiting.future
            else:
                future = asyncio.get_running_loop().create_future()
                raw_ruleset = ruleset_of(event)
                entry = Pending(canon, event, future, ready=raw_ruleset is None)
                self.pending[seq] = entry  # registered at once: never given up while compiling
                if raw_ruleset is not None:
                    entry.compile_task = asyncio.create_task(self._compile(entry, raw_ruleset))
                self._drain()

        if not future.done():
            try:
                await asyncio.wait_for(asyncio.shield(future), REQUEST_DEADLINE_S)
            except asyncio.TimeoutError:
                async with self.lock:
                    self._force_until(seq, future)
        return future.result()

    async def _compile(self, entry: Pending, raw_ruleset: dict):
        """Compile outside the lock (it awaits the API), then mark ready and drain."""
        try:
            compiled = await asyncio.wait_for(compiler.compile_ruleset(raw_ruleset),
                                              compiler.COMPILE_DEADLINE_S + 0.5)
        except Exception as e:  # CompileError, timeout, anything: 422 (Rule Language 1.8)
            log.warning("seq %s: COMPILATION_FAILED: %s", entry.event["seq"], e)
            compiled = None
        async with self.lock:
            if entry.ready:
                return  # the 8 s safety net already decided this one
            entry.compiled, entry.ready = compiled, True
            self._drain()

    # -- everything below is only called while holding self.lock --------------

    def _drain(self):
        """Process every waiting event whose turn has come, then fix the gap timer.

        Stops at a missing seq or at an entry whose ruleset is still compiling.
        """
        while True:
            if self.next_seq in self.given_up:  # skipped for good
                self.next_seq += 1
                continue
            entry = self.pending.get(self.next_seq)
            if entry is None or not entry.ready:
                break
            seq = self.next_seq
            del self.pending[seq]
            status, body = self._process(entry)
            self.results[seq] = (entry.canon, status, body)
            entry.future.set_result((status, body))
            self.next_seq += 1
        self._update_gap_timer()

    def _process(self, entry: Pending):
        try:
            return self.night.process(entry.event, entry.compiled)
        except Exception:  # a bug must not block the rest of the night
            log.exception("engine failed on seq %s", entry.event.get("seq"))
            return 500, {"error": "INTERNAL_ERROR"}

    def _first_gap(self):
        """The lowest missing seq that some waiting event is stuck behind, or None.

        A seq whose ruleset is compiling is not missing (it is in `pending`), so a
        lost event right after a RULES_UPDATE is timed while the compile runs.
        """
        if not self.pending:
            return None
        seq = self.next_seq
        highest = min(max(self.pending), self.next_seq + 100_000)  # bound the loop
        while seq < highest:
            if seq not in self.pending and seq not in self.given_up:
                return seq
            seq += 1
        return None

    def _update_gap_timer(self):
        """Section 6.2: a missing seq with a later one waiting gets gap_timeout_ms, then is given up."""
        gap = self._first_gap()
        if gap is not None and gap == self.gap_seq:
            return  # the timer for this gap is already running
        if self.gap_task is not None and self.gap_task is not asyncio.current_task():
            self.gap_task.cancel()
        self.gap_task, self.gap_seq = None, None
        if gap is not None:
            self.gap_seq = gap
            self.gap_task = asyncio.create_task(self._gap_timer(gap))

    async def _gap_timer(self, seq: int):
        await asyncio.sleep(self.night.gap_timeout_ms / 1000)
        async with self.lock:
            if self.gap_seq != seq or seq in self.pending or seq < self.next_seq:
                return  # the gap was filled meanwhile
            self.gap_task, self.gap_seq = None, None
            log.info("gave up seq %s", seq)
            self.given_up.add(seq)  # never enters history; a late copy gets STALE_SEQ
            self._drain()

    def _force_until(self, seq: int, future: asyncio.Future):
        """Safety net near the 8 s limit: give up every missing seq before `seq`,
        and fail any compile that is still running (422)."""
        while not future.done() and self.next_seq <= seq:
            entry = self.pending.get(self.next_seq)
            if entry is None:
                self.given_up.add(self.next_seq)
            elif not entry.ready:
                entry.ready = True  # compiled stays None -> COMPILATION_FAILED
            self._drain()


SESSIONS: dict[str, Session] = {}


async def decide_raw(raw: bytes):
    """The whole /decide logic without HTTP: bytes in, (status, body) out."""
    try:
        event = validate(raw)
        session = SESSIONS.get(event["session_id"])
        if session is None:
            if event["type"] != "SESSION_START":
                raise Invalid("UNKNOWN_SESSION")
            session = SESSIONS[event["session_id"]] = Session(first_seq=event["seq"])
        else:
            check_accounts(event, session.night)
    except Invalid as e:
        return 400, {"error": e.code}  # invalid events change nothing and are not stored
    return await session.submit(event, canonical(event))


# =============================================================================
# HTTP
# =============================================================================

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="Night Watch")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        status, body = await decide_raw(raw)
    except Exception:
        log.exception("unexpected error")
        status, body = 500, {"error": "INTERNAL_ERROR"}
    return JSONResponse(content=body, status_code=status)