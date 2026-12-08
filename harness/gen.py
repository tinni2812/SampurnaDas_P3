"""Deterministic data generator: rule sets and carts. Pure stdlib, no dependency on app code."""
import random

# Two catalogue profiles. "realistic": 1000 SKUs / 40 categories (a 30-line cart touches a handful of rules).
# "dense": 150 SKUs / 12 categories - deliberately adversarial, hundreds of overlapping rules per cart.
PROFILES = {"realistic": (1000, 40), "dense": (150, 12)}


def sku(i): return f"SKU{i:04d}"


def gen_rules(seed: int, n: int, tag: str, profile: str = "realistic") -> list:
    N_SKUS, N_CATS = PROFILES[profile]
    """n rules whose ids start with `tag`, so a quote that mixes two versions is detectable from its trace."""
    rnd = random.Random(seed)
    rules = []

    def target():
        return {"sku": sku(rnd.randrange(N_SKUS))} if rnd.random() < 0.8 else {"category": f"CAT{rnd.randrange(N_CATS):02d}"}
    for i in range(n):
        r = {"id": f"{tag}-{i:04d}", "priority": rnd.randint(0, 9)}
        if rnd.random() < 0.35:
            r["group"] = f"{tag}-grp{rnd.randrange(40)}"
        k = rnd.random()
        if k < 0.50:
            r.update(type="percent_off", target=target(), percent=rnd.choice([5, 10, 15, 20, 25, 40]))
        elif k < 0.65:
            r.update(type="fixed_off", target=target(), amount=rnd.choice([100, 250, 500, 1000]))
        elif k < 0.80:
            r.update(type="bxgy", buy={"target": target(), "qty": rnd.randint(1, 2)}, get={"target": target(), "qty": 1})
        elif k < 0.92:
            r.update(type="bundle", price=rnd.choice([2500, 4000, 6000]),
                     items=[{"target": target(), "qty": 1}, {"target": target(), "qty": 1}])
        elif k < 0.98:
            r.update(type="spend_threshold", min_spend=rnd.choice([10000, 20000, 40000]),
                     discount={"type": "percent", "value": rnd.choice([5, 10])})
        else:
            r.update(type="nth_visit", n=rnd.randint(2, 5), discount={"type": "fixed", "value": 500})
        rules.append(r)
    return rules


def gen_cart(rnd: random.Random, lines: int = 30, customer: str | None = None, profile: str = "realistic") -> dict:
    N_SKUS, N_CATS = PROFILES[profile]
    ids = rnd.sample(range(N_SKUS), lines)
    return {"customer_id": customer, "visit_number": rnd.randint(1, 5),
            "lines": [{"sku": sku(i), "category": f"CAT{i % N_CATS:02d}", "unit_price": rnd.choice([499, 999, 1999, 2999, 4999]),
                       "qty": rnd.randint(1, 3)} for i in ids]}
