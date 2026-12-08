# Design – Promotion & pricing engine (P3)

## 1. The hard core (named before coding)
1. **Best-price stacking** is a set-packing problem over cart *units*; greedy fails (spec example: greedy $40.00 vs best $34.00).
2. **Once-per-30-days** must hold when two branches price one customer in the same second, across replicas, and survive abandoned orders.
3. **Atomic publish + exact replay**: no quote may mix two rule versions; a 3-month-old quote must reprice identically.
4. **Exact-sum spread**: an order discount split over lines must add to the cent so partial returns refund correctly.
5. **Latency**: pricing must not wait on the DB (p95 < 50 ms, 30 lines, 500 rules).

## 2. Assumptions
Money is integer minor units; percentages are applied per unit and **round down** (customer sees the floor of the saving). Carts carry `sku`, `category`, `unit_price`, `qty`, optional `customer_id` and `visit_number` (Nth visit this month – supplied by the caller). Item-level rules consume units (one promotion per unit); order-level rules (`spend_threshold`, `nth_visit`) act on the net total and never consume units. One rule per exclusivity group. Once-per-30-days is a rule flag (`limit_once_per_days`), counted per customer per rule.

## 3. Components
```
 client ─▶ nginx ─▶ app1 ┐   each app process:  API ─▶ service ─▶ engine (pure, no I/O)
                   app2 ┘                       │         │         ▲
                      │                         │         └▶ db.py  │ compiled rule set
                      ▼                         ▼                   │ (in-memory cache,
                 PostgreSQL ◀── registry poller (250 ms) ───────────┘  polls active pointer)
```
`rules.py` validates + compiles a version (canonical sort by priority desc, id asc; inverted sku/category index). `engine.py` is pure and deterministic. `registry.py` caches immutable compiled versions. `service.py` owns quote / redeem / confirm. All SQL is in `db.py`.

## 4. Data model (`app/schema.sql`)
`ruleset_versions(version, rules jsonb)` immutable · `active_ruleset(id=1, version)` one-row pointer · `quotes(id, customer_id, version, cart, blocked, result, parent_quote_id, redeem_result)` · `offer_claims(customer_id, rule_id, quote_id, window_days, status reserved|committed|released, reserved_until, claimed_at)`.
A quote stores its cart, its version **and the `blocked` set** (rules unavailable at that moment), so replay is a pure function of stored data.

## 5. How the hard parts work
**Search.** (a) The index returns only rules whose targets exist in the cart. (b) Rules sharing a unit or an exclusivity group are merged into *components*; components cannot interact, so each is solved alone. (c) Per component: ungrouped per-unit rules are always included (exact – they can only help); the rest (grouped per-unit, bxgy, bundle; top 16 by standalone saving) are explored by depth-first branch-and-bound over subsets in canonical order. For a subset, group rules take units first, then every unit takes its best per-unit rule. The bound is the sum over units of the best still-addable per-unit saving plus standalone savings of group rules. The search is **seeded with the greedy solution**, so it is never worse than greedy, and is capped by a deterministic *work* budget (400 rule applications) – not wall-clock, so every replica returns the same answer. If the budget or the 16-rule cap bites, `trace.search.exhausted/truncated` says so. Ties: lowest sorted canonical-index tuple (higher priority, then lower id).
**Consistency of publish.** Insert version + flip pointer in one transaction (advisory lock serialises version numbers). Replicas poll the pointer every 250 ms and swap a single reference to an immutable compiled object, so a quote sees exactly one version. Worst case a replica prices with the previous version for ≤250 ms after publish; the quote records which. Replay loads `quote.version` (LRU-cached), never the active one.
**Once-per-30-days.** Quoting only *reads* claims (unavailable rules are rejected with a reason). `POST /quotes/{id}/redeem` takes a per-customer `pg_advisory_xact_lock`, re-checks claims, and inserts `reserved` rows (15 min hold). If someone else holds the offer, the cart is repriced **without** it as a new quote (parent linked) and the reason is in the trace. `confirm` → `committed` (starts the 30-day window); `release` or hold expiry frees it, so an abandoned order never blocks the customer for 30 days. One lock per customer (not per rule) avoids lock-ordering deadlocks. Redeem is idempotent per quote (`SELECT … FOR UPDATE` + stored result).
**Spread.** Largest remainder over each line's net-after-item-discount; fractional ties go to the last line (333/333/334). Σ shares = discount exactly; a line's refund is its `net`.

## 6. What can fail
| Failure | Handling |
|---|---|
| Replica killed mid-redeem | one Postgres transaction → rolled back, nothing half-reserved; client retries (idempotent) |
| Postgres down | `/health` fails, nginx routes away; quotes need DB only to persist/read claims |
| Poller fails | replica keeps serving last good version, logs error |
| Worst-case rule density | work budget + rule cap; flagged in trace; still ≥ greedy |
| Abandoned order | reservation lapses after 15 min or `release` |
| Publish of invalid rules | validated before storing → 422, active version unchanged |

## 7. Left out on purpose (and the risk)
- **Stackable (non-consuming) item rules** – the "each unit used by one promotion" rule was the requirement; risk: marketing cannot express "extra 5% on top".
- **Threshold-vs-item coupling is not jointly optimised**: item savings are maximised first, then order rules use the resulting net. A cart where a smaller item saving would keep it above a spend threshold can price slightly higher than the true optimum.
- Group-rule order beyond canonical order; partial-quantity returns; auth; claim-table cleanup job; rule simulation (Level 3).
