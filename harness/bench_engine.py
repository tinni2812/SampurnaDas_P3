"""Engine-only benchmark (no DB/HTTP): 500 rules, 30-line carts.   python harness/bench_engine.py [realistic|dense] [n_carts]"""
import os, random, statistics, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from app.engine import price_cart
from app.rules import CompiledRuleSet
from gen import gen_cart, gen_rules

profile = sys.argv[1] if len(sys.argv) > 1 else "realistic"
N = int(sys.argv[2]) if len(sys.argv) > 2 else 1000
rs = CompiledRuleSet(gen_rules(1, 500, "B", profile))
rnd = random.Random(2)
carts = [gen_cart(rnd, 30, None, profile) for _ in range(N)]
lat, exhausted, leaves = [], 0, []
for c in carts:
    t = time.perf_counter()
    r = price_cart(rs, c, {}, 1)
    lat.append((time.perf_counter() - t) * 1000)
    exhausted += r["trace"]["search"]["exhausted"]
    leaves.append(r["trace"]["search"]["leaves"])
lat.sort()
q = lambda p: lat[min(len(lat) - 1, int(len(lat) * p))]
print(f"profile={profile} carts={N} rules=500 lines=30  p50={q(.5):.2f}ms p95={q(.95):.2f}ms p99={q(.99):.2f}ms max={lat[-1]:.2f}ms "
      f"mean_leaves={statistics.mean(leaves):.1f} budget_exhausted={exhausted}")
