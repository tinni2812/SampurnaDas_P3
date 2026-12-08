"""Engine tests (stdlib unittest, no DB):  python -m unittest discover -s tests -v
They target the risky parts: stacking search, exclusivity, tie-breaks, exact-sum spread, determinism."""
import json
import random
import unittest

from app.engine import MAX_WORK_PER_COMPONENT, _apply, expand_units, price_cart, spread
from app.rules import CompiledRuleSet

ALREADY = "once_per_30_days_already_redeemed"


def cart(*lines, **kw):
    return {"lines": [{"sku": s, "category": c, "unit_price": p, "qty": q} for s, c, p, q in lines], **kw}


def tgt(sku=None, cat=None):
    return {"sku": sku} if sku else {"category": cat}


class SpecExamples(unittest.TestCase):
    def test_greedy_is_wrong_best_price_34_00(self):
        rs = CompiledRuleSet([
            {"id": "X", "type": "bxgy", "priority": 10, "buy": {"target": tgt("shirt"), "qty": 2},
             "get": {"target": tgt("cap"), "qty": 1}},
            {"id": "Y", "type": "percent_off", "priority": 5, "target": tgt("shirt"), "percent": 40}])
        r = price_cart(rs, cart(("shirt", "apparel", 2000, 2), ("cap", "acc", 1000, 1)), version=12)
        self.assertEqual(r["total"], 3400)  # greedy (X first) would give 4000
        self.assertEqual(r["trace"]["applied"], [{"rule": "Y", "type": "percent_off",
                                                  "units": ["shirt#1", "shirt#2"], "saving": 1600}])
        self.assertEqual(r["trace"]["rejected"], [{"rule": "X", "reason": "worse_total"}])
        self.assertEqual(r["trace"]["version"], 12)

    def test_exclusivity_group_picks_lower_total(self):
        rs = CompiledRuleSet([
            {"id": "P", "type": "percent_off", "group": "g", "target": tgt(cat="apparel"), "percent": 10},
            {"id": "Q", "type": "percent_off", "group": "g", "target": tgt(cat="apparel"), "percent": 15}])
        r = price_cart(rs, cart(("tee", "apparel", 10000, 1)))
        self.assertEqual(r["total"], 8500)
        self.assertEqual([a["rule"] for a in r["trace"]["applied"]], ["Q"])
        self.assertEqual(r["trace"]["rejected"], [{"rule": "P", "reason": "exclusive_with:Q"}])

    def test_tie_break_is_deterministic_1000_runs(self):
        rs = CompiledRuleSet([
            {"id": "B", "type": "percent_off", "priority": 5, "group": "g", "target": tgt("tee"), "percent": 10},
            {"id": "A", "type": "percent_off", "priority": 5, "group": "g", "target": tgt("tee"), "percent": 10},
            {"id": "Z", "type": "fixed_off", "priority": 1, "target": tgt("tee"), "amount": 100}])
        c = cart(("tee", "apparel", 1000, 1))
        first = json.dumps(price_cart(rs, c), sort_keys=True)
        for _ in range(1000):
            self.assertEqual(json.dumps(price_cart(rs, c), sort_keys=True), first)
        self.assertEqual(price_cart(rs, c)["trace"]["applied"][0]["rule"], "A")  # same priority -> lower id

    def test_exact_spread_and_partial_return(self):
        rs = CompiledRuleSet([{"id": "T", "type": "spend_threshold", "min_spend": 0,
                               "discount": {"type": "fixed", "value": 1000}}])
        r = price_cart(rs, cart(("a", "x", 1000, 1), ("b", "x", 1000, 1), ("c", "x", 1000, 1)))
        self.assertEqual([l["discount"] for l in r["lines"]], [333, 333, 334])
        self.assertEqual(sum(l["discount"] for l in r["lines"]), r["total_discount"])
        self.assertEqual(1000 - r["lines"][2]["discount"], 666)  # refund for the line carrying 334
        self.assertEqual(r["lines"][2]["net"], 666)

    def test_once_per_30_days_blocked_is_traced(self):
        rs = CompiledRuleSet([{"id": "W", "type": "percent_off", "target": tgt("tee"), "percent": 10,
                               "limit_once_per_days": 30}])
        r = price_cart(rs, cart(("tee", "x", 1000, 1)), {"W": ALREADY})
        self.assertEqual(r["total"], 1000)
        self.assertEqual(r["trace"]["rejected"], [{"rule": "W", "reason": ALREADY}])


class RuleTypes(unittest.TestCase):
    def test_bxgy_same_pool_cheapest_free(self):
        rs = CompiledRuleSet([{"id": "B2G1", "type": "bxgy", "buy": {"target": tgt(cat="tee"), "qty": 2},
                               "get": {"target": tgt(cat="tee"), "qty": 1}}])
        r = price_cart(rs, cart(("s1", "tee", 3000, 1), ("s2", "tee", 2000, 1), ("s3", "tee", 1000, 1)))
        self.assertEqual(r["total"], 5000)

    def test_bxgy_different_targets(self):
        rs = CompiledRuleSet([{"id": "X", "type": "bxgy", "buy": {"target": tgt("shirt"), "qty": 1},
                               "get": {"target": tgt("cap"), "qty": 1}}])
        self.assertEqual(price_cart(rs, cart(("shirt", "a", 2000, 1), ("cap", "b", 500, 1)))["total"], 2000)
        self.assertEqual(price_cart(rs, cart(("cap", "b", 500, 1)))["total"], 500)  # no buy unit -> nothing

    def test_bundle_repeats_per_complete_set(self):
        rs = CompiledRuleSet([{"id": "BN", "type": "bundle", "price": 2000,
                               "items": [{"target": tgt("tee"), "qty": 1}, {"target": tgt("cap"), "qty": 1}]}])
        self.assertEqual(price_cart(rs, cart(("tee", "a", 1500, 1), ("cap", "b", 1000, 1)))["total"], 2000)
        self.assertEqual(price_cart(rs, cart(("tee", "a", 1500, 2), ("cap", "b", 1000, 2)))["total"], 4000)
        self.assertEqual(price_cart(rs, cart(("tee", "a", 1500, 2), ("cap", "b", 1000, 1)))["total"], 3500)

    def test_threshold_and_nth_visit(self):
        rs = CompiledRuleSet([
            {"id": "T", "type": "spend_threshold", "min_spend": 5000, "discount": {"type": "percent", "value": 10}},
            {"id": "N", "type": "nth_visit", "n": 3, "discount": {"type": "fixed", "value": 500}}])
        self.assertEqual(price_cart(rs, cart(("a", "x", 10000, 1)))["total"], 9000)
        r = price_cart(rs, cart(("a", "x", 4000, 1)))
        self.assertEqual(r["total"], 4000)
        self.assertIn({"rule": "T", "reason": "threshold_not_met"}, r["trace"]["rejected"])
        self.assertIn({"rule": "N", "reason": "visit_number_mismatch"}, r["trace"]["rejected"])
        r = price_cart(rs, cart(("a", "x", 4000, 1), visit_number=3))
        self.assertEqual(r["total"], 3500)

    def test_threshold_is_checked_on_net_after_item_discounts(self):
        rs = CompiledRuleSet([
            {"id": "I", "type": "percent_off", "target": tgt("a"), "percent": 50},
            {"id": "T", "type": "spend_threshold", "min_spend": 5000, "discount": {"type": "fixed", "value": 500}}])
        r = price_cart(rs, cart(("a", "x", 2000, 1), ("b", "x", 4000, 1)))  # 6000 -> 5000 after item -> T qualifies
        self.assertEqual(r["total"], 4500)

    def test_validation_errors(self):
        for bad in ({"id": "a", "type": "nope"},
                    {"id": "a", "type": "percent_off", "target": {"sku": "x"}, "percent": 0},
                    {"id": "a", "type": "percent_off", "target": {"sku": "x", "category": "y"}, "percent": 5},
                    {"id": "a", "type": "fixed_off", "target": {"sku": "x"}, "amount": 1.5},
                    {"id": "a", "type": "bundle", "items": [], "price": 1},
                    {"type": "percent_off"}):
            with self.assertRaises(ValueError):
                CompiledRuleSet([bad])
        ok = {"id": "a", "type": "percent_off", "target": {"sku": "x"}, "percent": 5}
        with self.assertRaises(ValueError):
            CompiledRuleSet([ok, ok])  # duplicate id


class SpreadProperties(unittest.TestCase):
    def test_exact_sum_bounds_and_determinism(self):
        rnd = random.Random(7)
        for _ in range(5000):
            n = rnd.randint(1, 12)
            w = [rnd.choice([0, 0, 1, 2, 3, 7, 100, 999, 12345]) for _ in range(n)]
            W = sum(w)
            if W == 0:
                self.assertEqual(spread(5, w), [0] * n)
                continue
            d = rnd.randint(0, W)
            s = spread(d, w)
            self.assertEqual(sum(s), d)                                   # not a cent lost or created
            self.assertEqual(s, spread(d, w))                             # deterministic
            for si, wi in zip(s, w):
                self.assertTrue(0 <= si <= wi)                            # never more than the line is worth
                self.assertLess(abs(si - d * wi / W), 1)                  # within one minor unit of exact share
                if wi == 0:
                    self.assertEqual(si, 0)

    def test_spec_example(self):
        self.assertEqual(spread(1000, [1000, 1000, 1000]), [333, 333, 334])


def random_case(rnd, item_only=False):
    skus = ["s1", "s2", "s3", "s4"]
    cats = {"s1": "c1", "s2": "c1", "s3": "c2", "s4": "c2"}
    lines = [{"sku": s, "category": cats[s], "unit_price": rnd.choice([500, 1000, 1999, 2500, 4000]),
              "qty": rnd.randint(1, 3)} for s in rnd.sample(skus, rnd.randint(1, 4))]

    def t():
        return rnd.choice([{"sku": rnd.choice(skus)}, {"category": rnd.choice(["c1", "c2"])}])
    rules = []
    for i in range(rnd.randint(2, 7)):
        kind = rnd.choice(["percent_off", "fixed_off", "bxgy", "bundle"] + ([] if item_only else ["spend_threshold"]))
        r = {"id": f"R{i}", "priority": rnd.randint(0, 3)}
        if rnd.random() < 0.3:
            r["group"] = rnd.choice(["g1", "g2"])
        if kind == "percent_off":
            r.update(type=kind, target=t(), percent=rnd.choice([5, 10, 25, 40]))
        elif kind == "fixed_off":
            r.update(type=kind, target=t(), amount=rnd.choice([100, 300, 700]))
        elif kind == "bxgy":
            r.update(type=kind, buy={"target": t(), "qty": rnd.randint(1, 2)}, get={"target": t(), "qty": 1})
        elif kind == "bundle":
            r.update(type=kind, price=rnd.choice([1500, 2500, 3500]),
                     items=[{"target": t(), "qty": 1}, {"target": t(), "qty": 1}])
        else:
            r.update(type=kind, min_spend=rnd.choice([1000, 4000]), discount={"type": "percent", "value": 10})
        rules.append(r)
    return CompiledRuleSet(rules), {"lines": lines}


def greedy_item_saving(rs, c):
    """Naive greedy: walk rules in priority order, keep a rule if it improves savings right now."""
    units = expand_units(c["lines"])
    present = {("sku", u.sku) for u in units} | {("category", u.category) for u in units}
    allowed, chosen, groups, cur = list(range(len(units))), [], set(), 0
    for r in rs.item_candidates(present):
        if r.group and r.group in groups:
            continue
        s = sum(a[2] for a in _apply(chosen + [r], units, allowed))
        if s > cur:
            chosen, cur = chosen + [r], s
            if r.group:
                groups.add(r.group)
    return cur


class SearchProperties(unittest.TestCase):
    def test_invariants_and_never_worse_than_greedy(self):
        rnd = random.Random(11)
        strictly_better = 0
        for _ in range(600):
            rs, c = random_case(rnd)
            r = price_cart(rs, c)
            self.assertEqual(sum(l["discount"] for l in r["lines"]), r["total_discount"])
            self.assertEqual(r["total"], r["subtotal"] - r["total_discount"])
            self.assertTrue(all(l["net"] >= 0 for l in r["lines"]))
            self.assertFalse(r["trace"]["search"]["exhausted"])
            self.assertEqual(r, price_cart(rs, c))
            g = greedy_item_saving(rs, c)
            self.assertGreaterEqual(r["item_discount"], g)
            strictly_better += r["item_discount"] > g
        self.assertGreater(strictly_better, 0)  # the generator really does produce carts where greedy loses

    def test_pruning_never_changes_the_answer(self):
        rnd = random.Random(5)
        for _ in range(600):
            rs, c = random_case(rnd, item_only=True)
            a, b = price_cart(rs, c, prune=True), price_cart(rs, c, prune=False)
            self.assertEqual(a["trace"]["applied"], b["trace"]["applied"])
            self.assertEqual(a["total"], b["total"])

    def test_leaf_budget_bounds_work_and_is_reported(self):
        rules = [{"id": f"P{i:03d}", "type": "percent_off", "target": {"sku": "s1"}, "percent": 1 + i % 50,
                  "group": f"g{i}"} for i in range(40)]  # 40 rules competing for the same units
        r = price_cart(CompiledRuleSet(rules), cart(("s1", "c", 1000, 3)))
        self.assertLessEqual(r["trace"]["search"]["leaves"], MAX_WORK_PER_COMPONENT + 50)
        self.assertGreater(r["total_discount"], 0)


if __name__ == "__main__":
    unittest.main()
