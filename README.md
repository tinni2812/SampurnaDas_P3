# Promotion & pricing engine (Aptos coding assessment – Problem P3)

Best-price stacking, versioned rule sets with atomic publish and exact replay, exact-sum discount spread, and
cross-replica once-per-30-days redemption. Two app replicas + PostgreSQL + nginx, started by one command.
Design and trade-offs: **DESIGN.md**.

## Run it
Requirements: Docker Desktop / Docker Engine with Compose v2.
```bash
docker compose up --build        # postgres + app1 + app2 + nginx on http://localhost:8080
curl localhost:8080/health       # {"status":"ok","replica":"app1","active_version":1}
```

## Try it
```bash
# publish a rule set (atomic; returns the new version)
curl -s -X POST localhost:8080/rulesets -H 'Content-Type: application/json' -d '{
 "rules":[
  {"id":"X","type":"bxgy","priority":10,"buy":{"target":{"sku":"shirt"},"qty":2},"get":{"target":{"sku":"cap"},"qty":1}},
  {"id":"Y","type":"percent_off","priority":5,"target":{"sku":"shirt"},"percent":40}]}'

# price the "greedy is wrong" cart: expect total 3400, rule Y applied, X rejected as worse_total
curl -s -X POST localhost:8080/quotes -H 'Content-Type: application/json' -d '{
 "lines":[{"sku":"shirt","category":"apparel","unit_price":2000,"qty":2},
          {"sku":"cap","category":"acc","unit_price":1000,"qty":1}]}'

curl -s localhost:8080/quotes/<quote_id>/replay          # repriced under the quote's ORIGINAL version, "match": true
curl -s localhost:8080/quotes/<quote_id>/lines/0/refund   # what the customer actually paid for line 0
```
Endpoints: `POST /rulesets` · `GET /rulesets/active` · `POST /quotes` · `GET /quotes/{id}` · `GET /quotes/{id}/replay` ·
`GET /quotes/{id}/lines/{n}/refund` · `POST /quotes/{id}/redeem|confirm|release` · `GET /health` (interactive docs at `/docs`).

### Rule JSON (all prices in integer minor units)
| type | fields |
|---|---|
| `percent_off` | `target`, `percent` (0,100] |
| `fixed_off` | `target`, `amount` (per unit) |
| `bxgy` | `buy:{target,qty}`, `get:{target,qty}` – cheapest eligible get-units free |
| `bundle` | `items:[{target,qty}…]`, `price` |
| `spend_threshold` | `min_spend`, `discount:{type:"percent"\|"fixed",value}` (net of item discounts) |
| `nth_visit` | `n`, `discount` (matches cart `visit_number`) |

Common optional fields: `priority` (higher wins ties), `group` (exclusivity group, ≤1 rule applies),
`limit_once_per_days` (once per customer per N days). `target` is `{"sku":…}` or `{"category":…}`.

## Tests
```bash
python -m unittest discover -s tests -v                 # engine tests, no dependencies, ~1 s
BASE_URL=http://localhost:8080 python -m unittest tests.test_api -v   # end-to-end, needs the stack running
```
Engine tests cover: the spec's worked examples (greedy-wrong $34.00, exclusivity, 1000-run tie-break determinism,
333/333/334 spread + 666 refund, once-per-30-days), every rule type, validation, spread properties (5,000 random cases:
exact sum, bounds, ±1 of exact share), "never worse than greedy and sometimes strictly better" on 600 random carts,
and "pruning never changes the answer" on 600 random carts.

## Harness (`harness/`)
`gen.py` data generator · `run_harness.py` load + invariant checker · `bench_engine.py` engine-only latency. No external services are called, so there is nothing to mock.
```bash
pip install -r requirements-dev.txt
python harness/run_harness.py --seconds 20 --rps 200      # exit code 0 only if every invariant holds
python harness/bench_engine.py realistic 500
```
The harness: publishes a 500-rule set; prices one cart 1,000× across both replicas (identical answers); runs 200 rps
while publishing a second version mid-load (no quote mixes versions, money invariants on every quote); replays 200 old
quotes; fires 200 concurrent redemptions of a once-per-30-days offer by one customer (exactly one wins, losers are
repriced with the reason in the trace; idempotent re-redeem; abandon → release path).

**Kill a replica during load:** `docker compose kill app1` in another terminal while the harness runs; nginx fails over to app2.

### Measured results
Engine only (500 rules, 30-line carts, one core, no HTTP/DB), `python harness/bench_engine.py`:
| profile | p50 | p95 | p99 | note |
|---|---|---|---|---|
| realistic (1,000 SKUs / 40 categories) | 7.8 ms | 14.7 ms | 19.7 ms | 54/500 carts hit the search budget (flagged approximate) |
| dense, adversarial (150 SKUs / 12 categories) | 19.3 ms | 32.4 ms | 37.7 ms | every cart hits the budget; still ≥ greedy |

**Full-stack harness results (20 seconds, 200 rps)**

- Requests: 4,000
- Errors: 0
- Replicas: app1 = 2,001, app2 = 1,999
- P50: 21.2 ms
- P95: 59.4 ms
- P99: 100.9 ms
- Maximum: 200.2 ms
- Versions seen: 11 = 2,025, 12 = 1,975
- Approximate searches: 217/4,000
- Replay: 200/200 matching
- Redemption: 1 winner, 199 losers

Result: ALL INVARIANTS HELD.

Performance target: MISSED (P95 target below 50 ms).

## Known limits
- Search is exact only when the component fits the work budget (400 rule applications) and ≤16 branching rules; otherwise it returns the best found (never worse than greedy) and says so in `trace.search`.
- Threshold-vs-item-discount coupling is not jointly optimised (see DESIGN §7). Item rules are non-stackable only.
- Pricing is CPU-bound pure Python: each replica runs 2 worker processes; the p95 target depends on host cores.
- A replica can price with the previous rule version for ≤250 ms after a publish (the quote records the version it used).
- `confirm`/`release` take the *original* quote id passed to `redeem`. No auth. No cleanup job for old claims/quotes.

## With another week
Joint optimisation of order-level thresholds (Pareto frontier per component); stackable item rules; rule simulation
over historical quotes (Level 3); property tests with Hypothesis; LISTEN/NOTIFY instead of polling; claim/quote retention job;
partial-quantity returns; Prometheus metrics and a Rust/Cython hot path if the profile shows pure Python is the limit.
