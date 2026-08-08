"""Settlement Feasibility & Fee Engine Implementation.

Implements evaluate_offer adhering to ASSIGNMENT.md, UNDERSTANDING.md, and tests/test_cases.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from itertools import combinations
from typing import Sequence

from feasibility.models import (
    Client,
    CreditorRules,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
)


@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    date: date | None = None
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:
            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


# ---------------------------------------------------------------------------
# Helpers & Math
# ---------------------------------------------------------------------------

def round_half_up(val: float | Decimal) -> int:
    """Explicit round-half-up away from zero (not round-half-to-even)."""
    d = Decimal(str(val))
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def get_tier_floor(i: int, tiers: list[tuple[int, int]]) -> int:
    """1-based payment position floor from tier rules."""
    applicable = [min_cents for from_pos, min_cents in tiers if from_pos <= i]
    return max(applicable) if applicable else 0


def get_base_floor(i: int, rules: CreditorRules) -> int:
    """1-based payment position base floor (max of base min and tier floor)."""
    tf = get_tier_floor(i, rules.min_payment_tiers)
    return max(rules.min_payment_cents, tf)


def get_generation_floor(i: int, rules: CreditorRules) -> int:
    """Position floor for candidate generation accounting for max_token_pays."""
    bf = get_base_floor(i, rules)
    if i > rules.max_token_pays and bf == rules.min_payment_cents:
        return rules.min_payment_cents + 1
    return bf


def validate_payment_sequence(
    payments: list[int], shape: str, k: int, offer_total: int, rules: CreditorRules
) -> bool:
    """Strictly validate all hard constraints on a candidate payment sequence."""
    if len(payments) != k:
        return False
    if sum(payments) != offer_total:
        return False

    # Non-decreasing
    for idx in range(len(payments) - 1):
        if payments[idx] > payments[idx + 1]:
            return False

    # Floors and token pay cap
    token_count = 0
    for idx, p in enumerate(payments, start=1):
        if p < get_base_floor(idx, rules):
            return False
        if p == rules.min_payment_cents:
            token_count += 1

    if token_count > rules.max_token_pays:
        return False

    # Shape specific checks
    if shape == "even":
        q, r = divmod(offer_total, k)
        expected = [q] * (k - r) + [q + 1] * r
        if payments != expected:
            return False

    elif shape == "balloon":
        if not rules.is_ballooning_allowed:
            return False

    elif shape == "staircase":
        if rules.even_pays or rules.is_ballooning_allowed:
            return False
        distinct_levels = len(set(payments))
        if distinct_levels > rules.max_segments:
            return False

    return True


# ---------------------------------------------------------------------------
# Ledger Simulation & Fee Allocation
# ---------------------------------------------------------------------------

def simulate_no_fee(
    client: Client,
    rules: CreditorRules,
    payments: list[int],
    payment_dates: list[date],
    extra_lump: tuple[int, date] | None = None,
    monthly_increment: int = 0,
) -> tuple[bool, dict[date, int]]:
    """Simulate date-by-date running balance WITHOUT program fee."""
    balance = client.current_balance_cents
    credits: dict[date, int] = {}
    debits: dict[date, int] = {}

    for entry in client.ledger:
        if entry.date <= client.as_of_date:
            continue
        if entry.type == "credit":
            credits[entry.date] = credits.get(entry.date, 0) + entry.amount_cents + monthly_increment
        elif entry.type == "debit":
            debits[entry.date] = debits.get(entry.date, 0) + entry.amount_cents

    if extra_lump is not None:
        lump_amt, lump_date = extra_lump
        credits[lump_date] = credits.get(lump_date, 0) + lump_amt

    for idx, d in enumerate(payment_dates):
        p = payments[idx]
        if p > 0:
            debits[d] = debits.get(d, 0) + p + rules.bank_fee_cents

    all_dates = sorted(set(list(credits.keys()) + list(debits.keys())))
    no_fee_balances: dict[date, int] = {}

    for d in all_dates:
        c = credits.get(d, 0)
        deb = debits.get(d, 0)
        balance += c
        if balance < 0:
            return False, {}
        balance -= deb
        if balance < 0:
            return False, {}
        no_fee_balances[d] = balance

    return True, no_fee_balances


def allocate_fee_earliest(
    no_fee_balances: dict[date, int],
    allowed_fee_dates: list[date],
    program_fee_total: int,
    initial_balance: int = 0
) -> dict[date, int] | None:
    """Allocate program fee as early as possible using suffix minimum liquidity tracking."""
    if program_fee_total == 0:
        return {}

    sorted_sim_dates = sorted(no_fee_balances.keys())
    
    # The balance after all activity is the last recorded balance, or initial if no activity
    final_balance = no_fee_balances[sorted_sim_dates[-1]] if sorted_sim_dates else initial_balance

    collected = 0
    fee_plan: dict[date, int] = {}

    for fee_date in allowed_fee_dates:
        future_sim_dates = [d for d in sorted_sim_dates if d >= fee_date]
        
        if not future_sim_dates:
            # No activity on or after this fee date, balance remains at final_balance
            suffix_min = final_balance
        else:
            suffix_min = min(no_fee_balances[d] for d in future_sim_dates)
            
        if suffix_min < 0:
            return None

        target_cumulative = min(program_fee_total, suffix_min)
        if target_cumulative > collected:
            diff = target_cumulative - collected
            fee_plan[fee_date] = diff
            collected = target_cumulative

        if collected == program_fee_total:
            break

    if collected < program_fee_total:
        return None

    return fee_plan


def simulate_full_schedule(
    client: Client,
    rules: CreditorRules,
    payments: list[int],
    payment_dates: list[date],
    fee_plan: dict[date, int],
    extra_lump: tuple[int, date] | None = None,
    monthly_increment: int = 0,
) -> tuple[bool, list[ScheduleRow]]:
    """Simulate full schedule including creditor payments, bank fees, and program fees."""
    balance = client.current_balance_cents
    credits: dict[date, int] = {}
    debits: dict[date, int] = {}

    for entry in client.ledger:
        if entry.date <= client.as_of_date:
            continue
        if entry.type == "credit":
            credits[entry.date] = credits.get(entry.date, 0) + entry.amount_cents + monthly_increment
        elif entry.type == "debit":
            debits[entry.date] = debits.get(entry.date, 0) + entry.amount_cents

    if extra_lump is not None:
        lump_amt, lump_date = extra_lump
        credits[lump_date] = credits.get(lump_date, 0) + lump_amt

    c_pmts: dict[date, int] = {}
    b_fees: dict[date, int] = {}
    p_fees: dict[date, int] = {}

    for idx, d in enumerate(payment_dates):
        p = payments[idx]
        if p > 0:
            c_pmts[d] = p
            b_fees[d] = rules.bank_fee_cents
            debits[d] = debits.get(d, 0) + p + rules.bank_fee_cents

    for f_date, f_amt in fee_plan.items():
        p_fees[f_date] = p_fees.get(f_date, 0) + f_amt
        debits[f_date] = debits.get(f_date, 0) + f_amt

    all_dates = sorted(set(list(credits.keys()) + list(debits.keys())))
    rows: list[ScheduleRow] = []

    for d in all_dates:
        c = credits.get(d, 0)
        deb = debits.get(d, 0)
        balance += c
        if balance < 0:
            return False, []
        balance -= deb
        if balance < 0:
            return False, []

        cp = c_pmts.get(d, 0)
        bf = b_fees.get(d, 0)
        pf = p_fees.get(d, 0)

        if cp > 0 or pf > 0 or bf > 0:
            rows.append(
                ScheduleRow(
                    date=d,
                    creditor_payment_cents=cp,
                    program_fee_cents=pf,
                    bank_fee_cents=bf,
                    balance_cents=balance,
                )
            )

    return True, rows


# ---------------------------------------------------------------------------
# Candidate Generators
# ---------------------------------------------------------------------------

def generate_even_candidates(k: int, offer_total: int) -> list[list[int]]:
    q, r = divmod(offer_total, k)
    return [[q] * (k - r) + [q + 1] * r]


def generate_balloon_candidates(k: int, offer_total: int, rules: CreditorRules) -> list[list[int]]:
    if k == 1:
        return [[offer_total]]

    candidates: list[list[int]] = []
    
    # Baseline minimal-early balloon
    early = []
    curr_min = 0
    token_count = 0

    for i in range(1, k):
        fl = get_generation_floor(i, rules)
        val = max(fl, curr_min)
        if val == rules.min_payment_cents:
            token_count += 1
            if token_count > rules.max_token_pays:
                val = rules.min_payment_cents + 1
        early.append(val)
        curr_min = val

    rem = offer_total - sum(early)
    if rem >= early[-1] and rem >= get_base_floor(k, rules):
        candidates.append(early + [rem])

    # Fallback: If baseline fails, try an even distribution (which is valid under balloon rules)
    if not candidates:
        q, r = divmod(offer_total, k)
        candidates.append([q] * (k - r) + [q + 1] * r)

    return candidates


def generate_staircase_candidates(k: int, offer_total: int, rules: CreditorRules) -> list[list[int]]:
    if k == 1:
        return [[offer_total]]

    candidates: list[list[int]] = []
    max_segs = min(rules.max_segments, k)

    for num_segs in range(1, max_segs + 1):
        if num_segs == 1:
            if offer_total % k == 0:
                candidates.append([offer_total // k] * k)
            continue

        for cuts in combinations(range(1, k), num_segs - 1):
            seg_lengths = []
            prev = 0
            for cut in cuts:
                seg_lengths.append(cut - prev)
                prev = cut
            seg_lengths.append(k - prev)

            base_levels = []
            pos = 1
            for seg_len in seg_lengths:
                seg_min = max(get_generation_floor(p, rules) for p in range(pos, pos + seg_len))
                base_levels.append(seg_min)
                pos += seg_len

            for i in range(1, len(base_levels)):
                if base_levels[i] <= base_levels[i - 1]:
                    base_levels[i] = base_levels[i - 1] + 1

            min_sum = sum(l * v for l, v in zip(seg_lengths, base_levels))
            if min_sum > offer_total:
                continue

            rem_cents = offer_total - min_sum
            levels = list(base_levels)
            levels[-1] += rem_cents // seg_lengths[-1]
            rem_rem = rem_cents % seg_lengths[-1]
            
            seq = []
            for seg_len, lvl in zip(seg_lengths, levels):
                seq.extend([lvl] * seg_len)

            if rem_rem > 0:
                for i in range(1, rem_rem + 1):
                    seq[-i] += 1

            candidates.append(seq)

    return candidates


# ---------------------------------------------------------------------------
# Core Solver & Evaluator
# ---------------------------------------------------------------------------

@dataclass
class CandidateSolution:
    payments: list[int]
    payment_dates: list[date]
    fee_plan: dict[date, int]
    rows: list[ScheduleRow]
    cum_fee_vector: list[int]
    pay_shape_used: str
    k: int


def search_best_schedule(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    extra_lump: tuple[int, date] | None = None,
    monthly_increment: int = 0,
) -> CandidateSolution | None:

    creditor_balance = getattr(offer, "creditor_balance_cents", offer.current_balance_cents)
    offer_total = round_half_up(offer.settlement_pct * creditor_balance)
    program_fee_total = round_half_up(rules.program_fee_pct * offer.original_balance_cents)

    fpd = offer.first_payment_date if offer.first_payment_date is not None else default_first_payment_date(client)
    horizon = client.last_draft_date

    max_k_rules = min(rules.max_terms, rules.max_payments)
    raw_dates = monthly_payment_dates(fpd, max_k_rules)
    cadence_dates = [d for d in raw_dates if d <= horizon]
    max_k = len(cadence_dates)

    if max_k == 0:
        return None

    if rules.even_pays:
        shape = "even"
    elif rules.is_ballooning_allowed:
        shape = "balloon"
    else:
        shape = "staircase"

    allowed_fee_dates = cadence_dates

    best: CandidateSolution | None = None

    for k in range(1, max_k + 1):
        payment_dates = cadence_dates[:k]

        if shape == "even":
            candidates = generate_even_candidates(k, offer_total)
        elif shape == "balloon":
            candidates = generate_balloon_candidates(k, offer_total, rules)
        else:
            candidates = generate_staircase_candidates(k, offer_total, rules)

        for pmts in candidates:
            if not validate_payment_sequence(pmts, shape, k, offer_total, rules):
                continue

            no_fee_ok, no_fee_balances = simulate_no_fee(
                client, rules, pmts, payment_dates, extra_lump, monthly_increment
            )
            if not no_fee_ok:
                continue

            fee_plan = allocate_fee_earliest(no_fee_balances, allowed_fee_dates, program_fee_total, client.current_balance_cents)
            if fee_plan is None:
                continue

            full_ok, rows = simulate_full_schedule(
                client, rules, pmts, payment_dates, fee_plan, extra_lump, monthly_increment
            )
            if not full_ok:
                continue

            cum_fees = []
            running_fee = 0
            for f_date in allowed_fee_dates:
                running_fee += fee_plan.get(f_date, 0)
                cum_fees.append(running_fee)

            cand = CandidateSolution(
                payments=pmts,
                payment_dates=payment_dates,
                fee_plan=fee_plan,
                rows=rows,
                cum_fee_vector=cum_fees,
                pay_shape_used=shape,
                k=k,
            )

            if best is None or cand.cum_fee_vector > best.cum_fee_vector:
                best = cand

    return best


def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    """Evaluate a single offer and return a Result.

    See ASSIGNMENT.md for full specification.
    """
    sol = search_best_schedule(client, offer, rules)
    if sol is not None:
        return Result(
            feasible=True,
            pay_shape_used=sol.pay_shape_used,
            schedule=sol.rows,
            additional_funds=None,
        )

    # Infeasible -> Compute Part 2 Minimum Additional Funds
    creditor_balance = getattr(offer, "creditor_balance_cents", offer.current_balance_cents)
    offer_total = round_half_up(offer.settlement_pct * creditor_balance)

    # 1. Lump Sum Search
    lump_date = max(client.as_of_date + timedelta(days=1), client.first_draft_date)

    low_lump = 0
    high_lump = 100_000
    
    while search_best_schedule(client, offer, rules, extra_lump=(high_lump, lump_date)) is None:
        high_lump *= 2
        if high_lump > 100_000_000:
            break

    best_lump = None

    while low_lump <= high_lump:
        mid = (low_lump + high_lump) // 2
        res = search_best_schedule(client, offer, rules, extra_lump=(mid, lump_date))
        if res is not None:
            best_lump = mid
            high_lump = mid - 1
        else:
            low_lump = mid + 1

    if best_lump is None:
        best_lump = 0

    lump_limit = round_half_up(0.65 * offer_total)
    lump_ok = best_lump <= lump_limit
    lump_reason = "" if lump_ok else "Exceeds 65% of settlement offer total"

    lump_option = FundsOption(
        amount_cents=best_lump,
        within_guardrail=lump_ok,
        reason=lump_reason,
        date=lump_date,
    )

    # 2. Monthly Increment Search
    future_drafts = [e for e in client.ledger if e.type == "credit" and e.date > client.as_of_date]
    num_drafts = len(future_drafts)

    low_inc = 0
    high_inc = 100_000
    
    while search_best_schedule(client, offer, rules, monthly_increment=high_inc) is None:
        high_inc *= 2
        if high_inc > 100_000_000:
            break

    best_inc = None

    while low_inc <= high_inc:
        mid = (low_inc + high_inc) // 2
        res = search_best_schedule(client, offer, rules, monthly_increment=mid)
        if res is not None:
            best_inc = mid
            high_inc = mid - 1
        else:
            low_inc = mid + 1

    if best_inc is None:
        best_inc = 0

    inc_limit = max(10000, round_half_up(0.40 * client.draft_amount_cents))
    inc_ok = best_inc <= inc_limit
    inc_reason = "" if inc_ok else "Exceeds monthly draft increment limit"

    inc_option = FundsOption(
        amount_cents=best_inc,
        within_guardrail=inc_ok,
        reason=inc_reason,
        num_drafts=num_drafts,
    )

    return Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=AdditionalFunds(
            lump_sum=lump_option,
            monthly_increment=inc_option,
        ),
    )
