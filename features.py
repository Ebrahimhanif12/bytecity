"""Night Watch - facts and features (Rule Language 1.5, 1.6 and the keyword table).

PHASE 1 STUB: returns no facts.

Phase 2 will compute, for the current event, every fact that an enabled rule of
the live ruleset reads, from:
  - the event itself (event.<path>)
  - built-in facts (account.balance, txn.hour, counterparty.is_new, ...)
  - features over night.history (f.<name>); night.history holds every earlier
    processed event in seq order, NOT including the current one.
"""


def facts_for(ruleset, event: dict, night) -> dict:
    """PHASE 1 STUB: {fact keyword: value or None}."""
    return {}
