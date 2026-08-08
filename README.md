# Settlement Feasibility & Fee Engine — Take-home

Welcome, and thanks for taking the time. The full problem is in
[`ASSIGNMENT.md`](./ASSIGNMENT.md). This README is just orientation.

## The task in one line

Given a client's escrow account, a settlement offer, and a creditor's rules,
decide whether the offer is affordable (and schedule it, collecting our fee as
early as allowed) or — if not — compute the minimum extra funding needed.

## Setup

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
```

## Layout

```
hiring_takehome/
├── ASSIGNMENT.md            # full specification — read this
├── feasibility/
│   ├── models.py            # data models, JSON loaders, date/EOM helpers (provided)
│   └── engine.py            # >>> implement evaluate_offer here <<< (+ Result shape)
├── cases/                   # four example cases (client.json / offer.json / creditor_rules.json)
│   ├── case1_feasible_even
│   ├── case2_infeasible_minima
│   ├── case3_balloon
│   └── case4_tiers
├── tests/
│   ├── test_smoke.py        # scaffolding sanity tests (pass out of the box)
│   └── test_cases.py        # example expectations — make these pass, then add your own
├── run.py                   # python run.py cases/<case>
└── requirements.txt
```

## Run

```bash
# evaluate a single case (prints the Result as JSON)
python run.py cases/case1_feasible_even

# tests
pytest -q
```

Out of the box, `tests/test_smoke.py` passes and `tests/test_cases.py` fails —
the latter is your target. Go beyond those four cases with your own tests.

## What to submit

Your implementation, your tests, and a short README section describing:

- your approach and the alternatives you considered,
- **your interpretation of the payment shapes** (even / staircase / balloon — we
  left these loosely defined on purpose),
- assumptions you made, and known edge cases / limitations.

Budget ~5–6 hours. Prefer a correct, well-tested core over breadth. When in
doubt, write down your assumption and keep going.

---

## Implementation & Deliverables Summary

### 1. Approach & Alternatives Considered

- **Core Architecture (Generate → Validate → Simulate → Rank)**:
  - **Candidate Shape Generation**: Dynamically generates candidate payment sequences based on active creditor flags (`even_pays`, `is_ballooning_allowed`, or neither).
  - **Constraint Validation**: Enforces position floors $F_i$, token pay caps (`max_token_pays`), tier step-ups (`min_payment_tiers`), exact totals, non-decreasing order, and segment limits (`max_segments`).
  - **Date-by-Date Ledger Simulation**: Simulates cashflows date-by-date enforcing the Same-Day Rule (credits land before debits) and balance $\ge 0$.
  - **Suffix-Minimum Program Fee Allocation**: Tracks suffix minimum liquidity from each allowed fee date forward to greedily front-load program fees.
  - **Part 2 Monotonic Binary Search**: Calculates minimum Lump Sum ($L$) placed on `as_of_date + 1 day` and Monthly Increment ($X$) applied to all $N$ future drafts, validating guardrails.
- **Alternatives Considered & Rejected**: Naive greedy fee sweeping (rejected due to future liquidity risk) and linear search for Part 2 minima (rejected in favor of binary search).

### 2. Interpretation of Payment Shapes

- **Even (`even_pays: true`)**: All $k$ payments are as equal as possible ($q = \lfloor P_{\text{total}} / k \rfloor$). Any remainder cents $r = P_{\text{total}} \bmod k$ are added to the **latest** $r$ payments so the sequence stays non-decreasing (e.g. `[8333, 8333, 8334]`).
- **Balloon (`is_ballooning_allowed: true`)**: Early payments $p_1 \dots p_{k-1}$ sit strictly at their minimal allowed position floors ($F_i$). The final payment $p_k$ absorbs all remaining debt (the "balloon"). `max_segments` is ignored, allowing multiple step-ups driven by tiers or token rules.
- **Staircase (`even_pays: false`, `is_ballooning_allowed: false`)**: Payments step up over time across discrete levels, bounded by at most `max_segments` distinct payment levels. Remainder cents are allocated to higher/later segments to keep early payments low and maximize early fee collection.

### 3. Assumptions Made

1. **Offer Balance Field Compatibility**: Accepts `offer.creditor_balance_cents` (assignment spec) or `offer.current_balance_cents` (JSON case files).
2. **Lump Sum Deposit Date**: Default placement date for the Part 2 Lump Sum deposit is `as_of_date + 1 day`.
3. **Future Drafts Definition**: Future drafts affected by Monthly Increment ($X$) are defined as all credit entries in `client.ledger` dated `> as_of_date`.
4. **Lexicographical Fee Ranking**: Candidates are ranked lexicographically by their cumulative program fee collection vector over time.

### 4. Known Edge Cases & Limitations

- **Same-Day Order**: Credits land before debits on the same date. A balance hitting exactly $0.00 mid-day before debits or at end-of-day is valid.
- **Horizon Deadline**: All creditor payment dates and fee collection dates must be <= last_draft_date.
- **Fee-Only Months**: Cadence dates i > k after creditor payments finish can collect uncollected program fee without incurring bank fees.
- **Explicit Round-Half-Up**: Uses `Decimal` with `ROUND_HALF_UP` away from zero (never Python's default round-half-to-even).

---

### 5. Mathematical & Logical Derivation of the Core Engine

#### A. Constraint Bounding Vector Space ($\Omega$)

A candidate payment sequence $\vec{p} = [p_1, p_2, \dots, p_k]$ is bounded within a valid feasibility region:

$$
\Omega = \left\{ \vec{p} \in \mathbb{Z}^k \;\mid\; \sum_{i=1}^k p_i = P_{\text{total}}, \quad p_1 \le p_2 \le \dots \le p_k, \quad p_i \ge F_i, \quad \|\vec{p}\|_{\text{token}} \le \operatorname{max\_token}, \quad \|\vec{p}\|_{\text{levels}} \le \operatorname{max\_seg} \right\}
$$

#### B. Suffix Minimum Program Fee Front-Loading (Mathematical Proof)

Let $B_0(t)$ be the simulated running balance on date $t$ **without any program fee debited**.

If we debit a cumulative program fee $F_{\text{cum}}(d)$ on date $d$, the updated running balance on any future date $t \ge d$ becomes:

$$
B(t) = B_0(t) - F_{\text{cum}}(d)
$$

To satisfy the non-negative feasibility rule ($B(t) \ge 0$ for all $t \ge d$), $F_{\text{cum}}(d)$ cannot exceed the minimum liquidity available anywhere in the future:

$$
F_{\text{cum}}(d) \le \min_{t \ge d} B_0(t)
$$

Thus, the maximum cumulative fee collectable by date $d$ is derived as:

$$
F_{\text{target}}(d) = \min\left(F_{\text{total}}, \quad \min_{t \ge d} B_0(t)\right)
$$

The incremental fee collected on date $d$ is:

$$
\Delta F(d) = \max\left(0, \quad F_{\text{target}}(d) - F_{\text{collected\_prev}}\right)
$$

This mathematical proof guarantees that fee front-loaded on date $d$ **never causes a negative balance on any future date $t \ge d$**.

#### C. Part 2 Monotonicity & Binary Search Derivation

Let $f(L)$ be a feasibility indicator function ($1$ if feasible, $0$ if infeasible) when adding a lump sum credit $L$. Since adding cash strictly increases running balance $B(t)$, $f(L)$ is **monotonically non-decreasing**:

$$
L_1 \le L_2 \implies f(L_1) \le f(L_2)
$$

Because feasibility is monotonic over $L \in [0, \infty)$, the minimum required lump sum $L^*$ is derived in $O(\log_2 M)$ steps via binary search:

$$
L^* = \min \{ L \in \mathbb{N}_0 \mid f(L) = 1 \}
$$

Similarly, adding a uniform monthly increment $X$ to all $N$ future drafts increases balance monotonically. Thus, $X^*$ is derived via binary search:

$$
X^* = \min \{ X \in \mathbb{N}_0 \mid g(X) = 1 \}
$$

#### D. Guardrail Validation Equations

- **Lump Sum Guardrail**:

$$
\operatorname{within\_guardrail}(L) = \begin{cases} \text{true} & \text{if } L \le \operatorname{round\_half\_up}(0.65 \times P_{\text{total}}) \\ \text{false} & \text{otherwise} \end{cases}
$$

- **Monthly Increment Guardrail**:

$$
\operatorname{within\_guardrail}(X) = \begin{cases} \text{true} & \text{if } X \le \max(10000, \, \operatorname{round\_half\_up}(0.40 \times \operatorname{draft\_amount})) \\ \text{false} & \text{otherwise} \end{cases}
$$

---

### 6. Step-by-Step Simulation Example

To understand how the mathematical equations execute in practice, consider a concrete simulation case:

#### A. Inputs

- **SDA Account**: Starts at \$0.00 on 2025-12-31. Monthly draft of **\$300.00** (30,000 cents) lands on the 1st of Jan, Feb, and Mar. Horizon = 2026-03-31.
- **Offer**: Settlement total $P_{\text{total}} =$ \$500.00 (50,000 cents) split over $k = 2$ months (\$250.00 each). First payment date = 2026-01-31.
- **Fees**: Flat bank fee $B =$ \$10.00 (1,000 cents) on payment dates. Total program fee $F_{\text{total}} =$ \$100.00 (10,000 cents).

---

#### B. Phase 1: No-Fee Simulation & Fee Target Calculation

(Note: All monetary values below are in USD)

| Date       | Event Description               | Net Cashflow | Balance Without Fee | Suffix Minimum | Max Fee Target         | Fee Swept Today | Cumulative Fee |
| :--------- | :------------------------------ | :----------- | :------------------ | :------------- | :--------------------- | :-------------- | :------------- |
| 2026-01-01 | Draft#1 arrives                 | +300.00      | 300.00              | 40.00          | 0.00 (Draft Date)      | 0.00            | 0.00           |
| 2026-01-31 | Pmt#1 (-250) + Bank Fee (-10)   | -260.00      | 40.00               | 40.00          | min(100, 40) = 40.00   | 40.00           | 40.00          |
| 2026-02-01 | Draft#2 arrives                 | +300.00      | 340.00              | 80.00          | 40.00 (Draft Date)     | 0.00            | 40.00          |
| 2026-02-28 | Pmt#2 (-250) + Bank Fee (-10)   | -260.00      | 80.00               | 80.00          | min(100, 80) = 80.00   | 40.00           | 80.00          |
| 2026-03-01 | Draft#3 arrives                 | +300.00      | 380.00              | 380.00         | 80.00 (Draft Date)     | 0.00            | 80.00          |
| 2026-03-31 | Fee-Only Date (Post-settlement) | 0.00         | 380.00              | 380.00         | min(100, 380) = 100.00 | 20.00           | 100.00         |

---

#### C. Phase 2: Final Output Schedule Table (Result JSON Representation)

(Note: All monetary values below are in USD)

| Date       | Transaction Type       | Creditor Payment | Bank Fee | Program Fee Swept | Total Debited Today | SDA End-of-Day Balance |
| :--------- | :--------------------- | :--------------- | :------- | :---------------- | :------------------ | :--------------------- |
| 2026-01-01 | Credit (Draft#1)       | 0.00             | 0.00     | 0.00              | +300.00 (Credit)    | 300.00                 |
| 2026-01-31 | Debits (Pmt#1 + Fees)  | 250.00           | 10.00    | 40.00             | -300.00             | 0.00                   |
| 2026-02-01 | Credit (Draft#2)       | 0.00             | 0.00     | 0.00              | +300.00 (Credit)    | 300.00                 |
| 2026-02-28 | Debits (Pmt#2 + Fees)  | 250.00           | 10.00    | 40.00             | -300.00             | 0.00                   |
| 2026-03-01 | Credit (Draft#3)       | 0.00             | 0.00     | 0.00              | +300.00 (Credit)    | 300.00                 |
| 2026-03-31 | Debit (Fee-Only Sweep) | 0.00             | 0.00     | 20.00             | -20.00              | 280.00                 |
