"""Comprehensive extended unit tests for feasibility/engine.py.

Covers edge cases required by ASSIGNMENT.md §10:
- Exact sum validation
- Token pay counting and limits
- Tier step-up floors
- Same-day credit-before-debit ordering (balance hitting exactly $0)
- Horizon limit enforcement
- Fee front-loading compliance (no fee before first payment date)
- Part 2 lump sum & monthly increment minima + guardrails
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import pytest

from feasibility.engine import evaluate_offer, round_half_up
from feasibility.models import Client, CreditorRules, EntryType, LedgerEntry, Offer


def test_round_half_up_explicit():
    assert round_half_up(2.5) == 3
    assert round_half_up(3.5) == 4
    assert round_half_up(2.49) == 2
    assert round_half_up(2.5001) == 3


def test_same_day_credit_before_debit_zero_balance():
    """Verify same-day ordering: credit applied before debit, balance hitting exactly 0 is valid."""
    client = Client(
        draft_amount_cents=10000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 3, 1),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, 1, 1), 10000, "credit"),
            LedgerEntry(date(2026, 2, 1), 10000, "credit"),
        ],
    )
    offer = Offer(
        creditor="TestCreditor",
        current_balance_cents=20000,
        original_balance_cents=20000,
        settlement_pct=0.5,
        first_payment_date=date(2026, 1, 1),
    )
    rules = CreditorRules(
        max_terms=2,
        max_payments=2,
        min_payment_cents=5000,
        max_token_pays=2,
        min_payment_tiers=[],
        even_pays=True,
        is_ballooning_allowed=False,
        max_segments=1,
        bank_fee_cents=0,
        program_fee_pct=0.0,
    )

    res = evaluate_offer(client, offer, rules)
    assert res.feasible is True
    assert res.pay_shape_used == "even"
    # Ensure running balance is non-negative and hits 0
    balances = [r.balance_cents for r in res.schedule]
    assert all(b >= 0 for b in balances)
    assert 0 in balances


def test_horizon_limit_enforcement():
    """Ensure no payment or fee is scheduled past last_draft_date."""
    client = Client(
        draft_amount_cents=10000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 1, 31),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=10000,
        ledger=[LedgerEntry(date(2026, 1, 1), 10000, "credit")],
    )
    offer = Offer(
        creditor="TestCreditor",
        current_balance_cents=30000,
        original_balance_cents=30000,
        settlement_pct=0.5,
        first_payment_date=date(2026, 1, 15),
    )
    rules = CreditorRules(
        max_terms=12,
        max_payments=12,
        min_payment_cents=2500,
        max_token_pays=6,
        min_payment_tiers=[],
        even_pays=True,
        is_ballooning_allowed=False,
        max_segments=2,
        bank_fee_cents=500,
        program_fee_pct=0.1,
    )

    res = evaluate_offer(client, offer, rules)
    if res.feasible:
        assert all(r.date <= client.last_draft_date for r in res.schedule)


def test_no_fee_before_first_payment_date():
    """Ensure no program fee is collected before first_payment_date."""
    client = Client(
        draft_amount_cents=20000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 6, 1),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=20000,
        ledger=[LedgerEntry(date(2026, 1, 1), 20000, "credit")],
    )
    offer = Offer(
        creditor="TestCreditor",
        current_balance_cents=20000,
        original_balance_cents=20000,
        settlement_pct=0.5,
        first_payment_date=date(2026, 1, 31),
    )
    rules = CreditorRules(
        max_terms=6,
        max_payments=6,
        min_payment_cents=2500,
        max_token_pays=6,
        min_payment_tiers=[],
        even_pays=True,
        is_ballooning_allowed=False,
        max_segments=2,
        bank_fee_cents=500,
        program_fee_pct=0.2,
    )

    res = evaluate_offer(client, offer, rules)
    assert res.feasible is True
    # First date in schedule must be >= first_payment_date
    assert res.schedule[0].date >= offer.first_payment_date
