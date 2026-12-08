"""Live harness: load, mid-load publish, invariant checker, replay check, concurrent redemption.

    python harness/run_harness.py                       # against http://localhost:8080 (docker compose up)
    BASE_URL=http://host:8080 python harness/run_harness.py --seconds 30 --rps 200

Exit code 0 only if every invariant held.  Needs: pip install httpx
"""
import argparse
import concurrent.futures as cf
import json
import os
import random
import statistics
import sys
import threading
import time
import uuid

import httpx

sys.path.insert(0, os.path.dirname(__file__))
from gen import gen_cart, gen_rules  # noqa: E402

BASE = os.environ.get("BASE_URL", "http://localhost:8080")
client = httpx.Client(base_url=BASE, timeout=60, limits=httpx.Limits(max_connections=300, max_keepalive_connections=150))
failures: list[str] = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print(f"  FAIL: {msg}")
    return cond


def section(t):
    print(f"\n== {t}")


def publish(rules, note):
    r = client.post("/rulesets", json={"rules": rules, "note": note})
    r.raise_for_status()
    time.sleep(0.7)  # let the other replica's 250ms poller pick the new pointer up
    return r.json()["version"]


def invariants(q, tag=None):
    """Money invariants that must hold for EVERY quote."""
    ok = True
    ok &= sum(l["discount"] for l in q["lines"]) == q["total_discount"]
    ok &= q["total"] == q["subtotal"] - q["total_discount"]
    ok &= sum(a["saving"] for a in q["trace"]["applied"]) == q["total_discount"]
    ok &= all(l["net"] >= 0 and l["discount"] == l["item_discount"] + l["order_discount"] for l in q["lines"])
    ok &= q["total"] >= 0
    if tag:  # a quote must not mix rules from two versions: every applied/rejected id carries the version's tag
        ok &= all(a["rule"].startswith(tag + "-") for a in q["trace"]["applied"])
        ok &= all(x["rule"].startswith(tag + "-") for x in q["trace"]["rejected"])
    return bool(ok)


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=20)
    ap.add_argument("--rps", type=int, default=200)
    ap.add_argument("--profile", default="realistic", choices=["realistic", "dense"])
    args = ap.parse_args()

    section("0. health")
    for _ in range(60):
        try:
            h = client.get("/health").json()
            break
        except Exception:
            time.sleep(1)
    else:
        print("service not reachable at", BASE)
        sys.exit(2)
    print("  ", h)

    section("1. publish rule set A (500 rules)")
    vA = publish(gen_rules(1, 500, "A", args.profile), "harness A")
    print("   version", vA)

    section("2. determinism: same cart priced 1000 times (spread over both replicas)")
    cart = gen_cart(random.Random(99), 30, None, args.profile)

    def price_once(_):
        r = client.post("/quotes", json=cart).json()
        r.pop("quote_id")
        return json.dumps(r, sort_keys=True)
    with cf.ThreadPoolExecutor(32) as ex:
        outs = set(ex.map(price_once, range(1000)))
    check(len(outs) == 1, f"same cart gave {len(outs)} different answers")

    section(f"3. load: {args.rps} rps for {args.seconds}s, publishing rule set B at the midpoint")
    tags = {vA: "A"}
    lat, quotes, replicas, errors = [], [], {}, []
    lock = threading.Lock()
    rnd = random.Random(5)
    carts = [gen_cart(rnd, 30, None, args.profile) for _ in range(args.rps * args.seconds)]

    def fire(c):
        t = time.perf_counter()
        try:
            r = client.post("/quotes", json=c)
            ms = (time.perf_counter() - t) * 1000
            body = r.json()
            with lock:
                lat.append(ms)
                replicas[r.headers.get("x-replica")] = replicas.get(r.headers.get("x-replica"), 0) + 1
                quotes.append(body)
            if r.status_code != 201:
                errors.append(r.status_code)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    def midpoint_publish():
        time.sleep(args.seconds / 2)
        v = publish(gen_rules(2, 500, "B", args.profile), "harness B")
        tags[v] = "B"
        print(f"   published version {v} mid-load")
    threading.Thread(target=midpoint_publish, daemon=True).start()
    start = time.perf_counter()
    with cf.ThreadPoolExecutor(128) as ex:
        futs = []
        for i, c in enumerate(carts):
            delay = start + i / args.rps - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            futs.append(ex.submit(fire, c))
        cf.wait(futs)
    time.sleep(1)
    print(f"   requests={len(lat)} errors={len(errors)} replicas={replicas}")
    print(f"   latency ms  p50={pct(lat,.5):.1f}  p95={pct(lat,.95):.1f}  p99={pct(lat,.99):.1f}  max={max(lat):.1f}")
    check(not errors, f"{len(errors)} failed requests, e.g. {errors[:3]}")
    check(len(replicas) >= 2, "load did not reach both replicas")
    bad = [q["quote_id"] for q in quotes if q["version"] not in tags or not invariants(q, tags.get(q["version"]))]
    check(not bad, f"{len(bad)} quotes broke money/version invariants, e.g. {bad[:3]}")
    print("   versions seen:", {v: sum(1 for q in quotes if q['version'] == v) for v in tags})
    check(len({q["version"] for q in quotes}) == 2, "expected quotes under exactly two versions (A and B)")
    ex_cnt = sum(q["trace"]["search"]["exhausted"] for q in quotes)
    print(f"   search budget exhausted (reported approximate) on {ex_cnt}/{len(quotes)} quotes")
    p95 = pct(lat, .95)
    print(f"   TARGET p95 < 50 ms: {'PASS' if p95 < 50 else 'MISS -> see README (profile + fix)'}")

    section("4. replay 200 old quotes (priced before and after the publish)")
    sample = random.Random(3).sample(quotes, min(200, len(quotes)))

    def replay(q):
        r = client.get(f"/quotes/{q['quote_id']}/replay").json()
        return r["match"] and r["replayed_total"] == q["total"] and r["version"] == q["version"]
    with cf.ThreadPoolExecutor(32) as ex:
        res = list(ex.map(replay, sample))
    check(all(res), f"{res.count(False)} of {len(res)} replays did not match")
    print(f"   matching replays: {res.count(True)}/{len(res)}")

    section("5. once-per-30-days: 200 concurrent redemptions by ONE customer across both replicas")
    rules = [{"id": "WELCOME", "type": "percent_off", "target": {"sku": "SKU0001"}, "percent": 20,
              "limit_once_per_days": 30},
             {"id": "C-bulk", "type": "fixed_off", "target": {"sku": "SKU0002"}, "amount": 100}]
    publish(rules, "harness C")
    cust = "cust-" + uuid.uuid4().hex[:8]
    c = {"customer_id": cust, "lines": [{"sku": "SKU0001", "category": "CAT01", "unit_price": 5000, "qty": 1},
                                        {"sku": "SKU0002", "category": "CAT02", "unit_price": 1000, "qty": 1}]}
    with cf.ThreadPoolExecutor(32) as ex:
        qids = list(ex.map(lambda _: client.post("/quotes", json=c).json()["quote_id"], range(200)))
    with cf.ThreadPoolExecutor(64) as ex:
        reds = list(ex.map(lambda q: client.post(f"/quotes/{q}/redeem").json(), qids))
    winners = [r for r in reds if "WELCOME" in r["redeemed_offers"]]
    check(len(winners) == 1, f"{len(winners)} redemptions got the once-per-30-days offer (expected exactly 1)")
    losers = [r for r in reds if "WELCOME" not in r["redeemed_offers"]]
    check(all(r["repriced"] and r["quote"]["total"] == 5900 and
              {"rule": "WELCOME", "reason": "once_per_30_days_already_redeemed"} in r["quote"]["trace"]["rejected"]
              for r in losers), "a losing order was not repriced without the offer, with the reason in the trace")
    print(f"   winners={len(winners)} losers={len(losers)} (losers repriced to 5900 vs winner {winners[0]['quote']['total'] if winners else '-'})")
    if winners:
        wq = next(q for q, r in zip(qids, reds) if "WELCOME" in r["redeemed_offers"])
        check(client.post(f"/quotes/{wq}/redeem").json() == winners[0], "re-redeeming the same quote was not idempotent")
        check(client.post(f"/quotes/{wq}/confirm").status_code == 200, "confirm failed")
        nxt = client.post("/quotes", json=c).json()
        check({"rule": "WELCOME", "reason": "once_per_30_days_already_redeemed"} in nxt["trace"]["rejected"],
              "a new quote for the same customer still offered WELCOME after commit")
        # abandonment path: another customer reserves, releases, and the offer is available again
        c2 = dict(c, customer_id="cust-" + uuid.uuid4().hex[:8])
        q1 = client.post("/quotes", json=c2).json()["quote_id"]
        client.post(f"/quotes/{q1}/redeem")
        client.post(f"/quotes/{q1}/release")
        q2 = client.post("/quotes", json=c2).json()
        check(any(a["rule"] == "WELCOME" for a in q2["trace"]["applied"]), "released claim was not available again")

    section("RESULT")
    if failures:
        print(f"FAILED ({len(failures)}):")
        for f in failures:
            print("  -", f)
        sys.exit(1)
    print("ALL INVARIANTS HELD")


if __name__ == "__main__":
    main()
