"""Pure best-price engine. No I/O, no clock, no randomness -> same input => same output on every replica.

Model
  * A cart is expanded to units. A unit can be consumed by at most ONE item-level promotion
    (percent_off, fixed_off, bxgy, bundle).  Order-level rules (spend_threshold, nth_visit) act on the
    net total and never consume units.  At most one rule per exclusivity group may apply.
  * Search (the hard core):
      1. rules are indexed -> only rules that can touch this cart are considered
      2. rules that share a unit or an exclusivity group are merged into independent COMPONENTS
         (components cannot influence each other, so each is optimised separately)
      3. each component: depth-first branch-and-bound over rule subsets in canonical order.
         For a subset, group rules (bxgy/bundle) take units in canonical order, then every remaining unit
         takes its best per-unit rule.  Bound = sum of standalone savings of chosen + still-addable rules.
         Search starts from the greedy solution; a deterministic work budget caps worst-case cost (reported in the trace).
  * Ties: the combination whose sorted canonical rule indexes is lexicographically smallest wins
    (i.e. higher priority first, then lower rule id).
"""
from __future__ import annotations

from .rules import GROUP, ORDER, PER_UNIT, CompiledRuleSet, Rule

MAX_WORK_PER_COMPONENT = 400   # deterministic work budget (rule applications), not wall-clock
MAX_SEARCH_RULES = 16          # rules actually branched on per component (best by standalone saving)
MAX_ORDER_RULES = 12


class Unit:
    __slots__ = ("uid", "sku", "category", "price", "line")

    def __init__(self, uid, sku, category, price, line):
        self.uid, self.sku, self.category, self.price, self.line = uid, sku, category, price, line


def expand_units(lines) -> list[Unit]:
    units, counters = [], {}
    for li, ln in enumerate(lines):
        for _ in range(ln["qty"]):
            c = counters[ln["sku"]] = counters.get(ln["sku"], 0) + 1
            units.append(Unit(f'{ln["sku"]}#{c}', ln["sku"], ln.get("category"), ln["unit_price"], li))
    return units


def _matches(u: Unit, t) -> bool:
    return u.sku == t[1] if t[0] == "sku" else u.category == t[1]


# ---------------------------------------------------------------- exact-sum spread
def spread(total: int, weights: list[int]) -> list[int]:
    """Largest-remainder split of `total` over `weights`; shares always sum to `total` exactly.
    Fractional-remainder ties go to the LAST line (333, 333, 334 for 1000 over three equal lines)."""
    w = sum(weights)
    if total == 0 or w == 0:
        return [0] * len(weights)
    if total > w:
        raise ValueError("cannot spread more than the total weight")
    shares = [total * x // w for x in weights]
    rem = total - sum(shares)
    order = sorted(range(len(weights)), key=lambda i: (-(total * weights[i] % w), -i))
    for i in order[:rem]:
        shares[i] += 1
    return shares


# ---------------------------------------------------------------- applying a set of item rules
def _unit_saving(r: Rule, u: Unit) -> int:
    if r.type == "percent_off":
        return u.price * r.p["pm"] // 100000
    return min(r.p["amt"], u.price)


def _bxgy(r: Rule, units, avail):
    (bt, bq), (gt, gq) = r.p["buy"], r.p["get"]
    used, saving = [], 0
    if bt == gt:  # "buy 2 get 1 free" on one pool: groups of bq+gq, most expensive first, cheapest of each group free
        elig = sorted((i for i in range(len(units)) if avail[i] and _matches(units[i], bt)),
                      key=lambda i: (-units[i].price, i))
        size = bq + gq
        for g in range(len(elig) // size):
            grp = elig[g * size:(g + 1) * size]
            s = sum(units[i].price for i in grp[bq:])
            if s <= 0:
                break
            used += grp
            saving += s
    else:
        while True:
            gets = sorted((i for i in range(len(units)) if avail[i] and _matches(units[i], gt)),
                          key=lambda i: (units[i].price, i))[:gq]
            if len(gets) < gq:
                break
            gs = set(gets)
            buys = sorted((i for i in range(len(units)) if avail[i] and i not in gs and _matches(units[i], bt)),
                          key=lambda i: (units[i].price, i))[:bq]
            if len(buys) < bq:
                break
            s = sum(units[i].price for i in gets)
            if s <= 0:
                break
            for i in gets + buys:
                avail[i] = False
            used += gets + buys
            saving += s
    for i in used:
        avail[i] = False
    return (used, saving) if saving > 0 else None


def _bundle(r: Rule, units, avail):
    slots, price = r.p["slots"], r.p["price"]
    used, saving = [], 0
    while True:
        pick, taken, ok = [], set(), True
        for t, q in slots:
            cand = sorted((i for i in range(len(units)) if avail[i] and i not in taken and _matches(units[i], t)),
                          key=lambda i: (-units[i].price, i))[:q]
            if len(cand) < q:
                ok = False
                break
            pick += cand
            taken.update(cand)
        if not ok:
            break
        s = sum(units[i].price for i in pick) - price
        if s <= 0:
            break
        for i in pick:
            avail[i] = False
        used += pick
        saving += s
    return (used, saving) if saving > 0 else None


def _apply(rules: list[Rule], units, allowed, ulist=None) -> list[tuple[Rule, list[int], int]]:
    """Deterministically apply a rule subset. Returns [(rule, unit_idx_list, saving)] sorted by canonical idx."""
    avail = [False] * len(units)
    for i in allowed:
        avail[i] = True
    out: dict[int, list] = {}
    for r in rules:  # rules arrive in canonical order
        if r.type in GROUP:
            res = (_bxgy if r.type == "bxgy" else _bundle)(r, units, avail)
            if res:
                out[r.idx] = [r, res[0], res[1]]
    per = [r for r in rules if r.type in PER_UNIT]
    if per:
        by_idx = {r.idx: r for r in per}
        for i in allowed:
            if not avail[i]:
                continue
            if ulist is not None:  # entries sorted by (-saving, canonical idx): first chosen entry = best, ties -> earlier rule
                best = next(((-ns, by_idx[ri]) for ns, ri in ulist.get(i, ()) if ri in by_idx), None)
            else:
                best = None
                for r in per:
                    if _matches(units[i], r.p["t"]):
                        s = _unit_saving(r, units[i])
                        if s > 0 and (best is None or s > best[0]):
                            best = (s, r)
            if best:
                e = out.setdefault(best[1].idx, [best[1], [], 0])
                e[1].append(i)
                e[2] += best[0]
                avail[i] = False
    return [tuple(out[k]) for k in sorted(out)]


# ---------------------------------------------------------------- component search (branch and bound)
def _components(rules: list[Rule], units):
    by_key: dict[tuple, list[int]] = {}
    for i, u in enumerate(units):
        by_key.setdefault(("sku", u.sku), []).append(i)
        if u.category is not None:
            by_key.setdefault(("category", u.category), []).append(i)
    parent = {r.idx: r.idx for r in rules}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    touched, unit_owner, group_owner = {}, {}, {}
    for r in rules:
        t = set()
        for k in r.tkeys:
            t.update(by_key.get(k, ()))
        touched[r.idx] = t
        for i in t:
            if i in unit_owner:
                union(r.idx, unit_owner[i])
            else:
                unit_owner[i] = r.idx
        if r.group:
            if r.group in group_owner:
                union(r.idx, group_owner[r.group])
            else:
                group_owner[r.group] = r.idx
    comps: dict[int, list[Rule]] = {}
    for r in rules:
        comps.setdefault(find(r.idx), []).append(r)
    result = []
    for root in sorted(comps):
        rs = comps[root]
        allowed = sorted(set().union(*(touched[r.idx] for r in rs)))
        result.append((rs, allowed))
    return result, touched


def _solve_component(rules: list[Rule], units, allowed, touched, stats, prune=True):
    """Returns (applications, not_applicable_rules, truncated_rules)."""
    ulist, standalone = {}, {}
    for r in rules:
        if r.type in PER_UNIT:
            tot = 0
            for i in touched[r.idx]:
                sv = _unit_saving(r, units[i])
                if sv > 0:
                    ulist.setdefault(i, []).append((-sv, r.idx))
                    tot += sv
            standalone[r.idx] = tot
        else:
            standalone[r.idx] = sum(a[2] for a in _apply([r], units, allowed))
    for lst in ulist.values():
        lst.sort()
    useless = [r for r in rules if standalone[r.idx] == 0]
    cands = [r for r in rules if standalone[r.idx] > 0]
    # Exact reduction: an UNGROUPED per-unit rule can only help (group rules take units first, then each unit
    # takes its best per-unit rule), so it is always included and never branched on.
    fixed = [r for r in cands if r.type in PER_UNIT and r.group is None]
    search = [r for r in cands if not (r.type in PER_UNIT and r.group is None)]
    truncated = []
    if len(search) > MAX_SEARCH_RULES:
        keep = sorted(search, key=lambda r: (-standalone[r.idx], r.idx))[:MAX_SEARCH_RULES]
        kept = {r.idx for r in keep}
        truncated = [r for r in search if r.idx not in kept]
        search = sorted(keep, key=lambda r: r.idx)
    k = len(search)
    fixed_idx = {r.idx for r in fixed}
    best = [None]  # (saving, key, apps)
    work = [0]

    def evaluate(chosen):
        work[0] += 1 + sum(1 for r in chosen if r.type in GROUP)
        stats["leaves"] += 1
        apps = _apply(sorted(chosen + fixed, key=lambda r: r.idx), units, allowed, ulist)
        sv = sum(a[2] for a in apps)
        key = tuple(a[0].idx for a in apps)
        if best[0] is None or sv > best[0][0] or (sv == best[0][0] and key < best[0][1]):
            best[0] = (sv, key, apps)
        return sv

    def bound(i, groups, chosen):
        ok = set(fixed_idx)
        gsum = 0
        for r in chosen:
            if r.type in PER_UNIT:
                ok.add(r.idx)
            else:
                gsum += standalone[r.idx]
        for j in range(i, k):
            r = search[j]
            if r.group is not None and r.group in groups:
                continue
            if r.type in PER_UNIT:
                ok.add(r.idx)
            else:
                gsum += standalone[r.idx]
        pu = 0
        for ents in ulist.values():  # tight per-unit bound: every unit gets its best addable per-unit rule
            for ns, ri in ents:
                if ri in ok:
                    pu -= ns
                    break
        return pu + gsum

    # seed with the greedy solution so the result is never worse than greedy, even if the budget runs out
    cur, chosen, groups = evaluate([]), [], set()
    for r in search:
        if r.group is not None and r.group in groups:
            continue
        sv = evaluate(chosen + [r])
        if sv > cur:
            cur, chosen = sv, chosen + [r]
            if r.group is not None:
                groups.add(r.group)

    def dfs(i, chosen, groups):
        if work[0] >= MAX_WORK_PER_COMPONENT:
            stats["exhausted"] = True
            return
        if prune and bound(i, groups, chosen) < best[0][0]:
            return
        if i == k:
            evaluate(chosen)
            return
        r = search[i]
        if r.group is None or r.group not in groups:
            dfs(i + 1, chosen + [r], groups | ({r.group} if r.group else set()))
        dfs(i + 1, chosen, groups)

    dfs(0, [], frozenset())
    return best[0][2], useless, truncated


# ---------------------------------------------------------------- order-level rules
def _order_disc(r: Rule, running: int) -> int:
    kind, val = r.p["disc"]
    return running * val // 100000 if kind == "percent" else min(val, running)


def _best_order(rules: list[Rule], net: int):
    """Best subset (<=1 per group), applied sequentially in canonical order on the running total."""
    if len(rules) > MAX_ORDER_RULES:
        rules = sorted(sorted(rules, key=lambda r: r.idx), key=lambda r: -_order_disc(r, net))[:MAX_ORDER_RULES]
        rules = sorted(rules, key=lambda r: r.idx)
    best = [(0, (), [])]

    def rec(i, chosen, groups):
        if i == len(rules):
            running, apps = net, []
            for r in chosen:
                d = _order_disc(r, running)
                if d > 0:
                    apps.append((r, d))
                    running -= d
            tot = net - running
            key = tuple(r.idx for r, _ in apps)
            if tot > best[0][0] or (tot == best[0][0] and key < best[0][1]):
                best[0] = (tot, key, apps)
            return
        r = rules[i]
        if r.group is None or r.group not in groups:
            rec(i + 1, chosen + [r], groups | ({r.group} if r.group else set()))
        rec(i + 1, chosen, groups)

    rec(0, [], frozenset())
    return best[0]


# ---------------------------------------------------------------- public entry point
def price_cart(rs: CompiledRuleSet, cart: dict, blocked: dict | None = None, version: int | None = None,
               prune: bool = True) -> dict:
    """blocked: {rule_id: reason} - rules the caller already knows are unavailable (e.g. once-per-30-days used)."""
    blocked = blocked or {}
    lines = cart["lines"]
    units = expand_units(lines)
    subtotal = sum(u.price for u in units)
    present = set()
    for u in units:
        present.add(("sku", u.sku))
        if u.category is not None:
            present.add(("category", u.category))

    rejected, considered = [], []
    for r in rs.item_candidates(present):
        if r.id in blocked:
            rejected.append((r.idx, {"rule": r.id, "reason": blocked[r.id]}))
        else:
            considered.append(r)

    stats = {"components": 0, "leaves": 0, "exhausted": False, "truncated": 0}
    apps = []
    comps, touched = _components(considered, units)
    for comp_rules, allowed in comps:
        stats["components"] += 1
        a, useless, trunc = _solve_component(comp_rules, units, allowed, touched, stats, prune)
        apps += a
        stats["truncated"] += len(trunc)
        rejected += [(r.idx, {"rule": r.id, "reason": "not_applicable"}) for r in useless]
        rejected += [(r.idx, {"rule": r.id, "reason": "search_truncated"}) for r in trunc]
    apps.sort(key=lambda a: a[0].idx)
    applied_item_ids = {a[0].id for a in apps}
    group_winner = {a[0].group: a[0].id for a in apps if a[0].group}
    for r in considered:
        if r.id in applied_item_ids or any(rej[1]["rule"] == r.id for rej in rejected):
            continue
        w = group_winner.get(r.group) if r.group else None
        rejected.append((r.idx, {"rule": r.id, "reason": f"exclusive_with:{w}" if w else "worse_total"}))

    item_by_line = [0] * len(lines)
    for r, idxs, s in apps:
        per_unit_total = s
        if r.type in PER_UNIT:
            for i in idxs:
                item_by_line[units[i].line] += _unit_saving(r, units[i])
        else:  # group rule: attribute saving to the lines of its consumed units, proportionally by unit price
            w = [units[i].price for i in idxs]
            for i, sh in zip(idxs, spread(per_unit_total, w)):
                item_by_line[units[i].line] += sh
    items_saving = sum(item_by_line)
    line_totals = [ln["unit_price"] * ln["qty"] for ln in lines]
    line_net_after_items = [t - d for t, d in zip(line_totals, item_by_line)]
    net = subtotal - items_saving

    # order-level rules
    eligible = []
    visit = cart.get("visit_number")
    for r in rs.order_rules:
        if r.id in blocked:
            rejected.append((r.idx, {"rule": r.id, "reason": blocked[r.id]}))
        elif r.group and r.group in group_winner:
            rejected.append((r.idx, {"rule": r.id, "reason": f"exclusive_with:{group_winner[r.group]}"}))
        elif r.type == "spend_threshold" and net < r.p["min"]:
            rejected.append((r.idx, {"rule": r.id, "reason": "threshold_not_met"}))
        elif r.type == "nth_visit" and visit != r.p["n"]:
            rejected.append((r.idx, {"rule": r.id, "reason": "visit_number_mismatch"}))
        else:
            eligible.append(r)
    order_total, _, order_apps = _best_order(eligible, net)
    chosen_order = {r.id for r, _ in order_apps}
    o_winner = {r.group: r.id for r, _ in order_apps if r.group}
    for r in eligible:
        if r.id not in chosen_order:
            w = o_winner.get(r.group) if r.group else None
            rejected.append((r.idx, {"rule": r.id, "reason": f"exclusive_with:{w}" if w else "worse_total"}))

    order_shares = spread(order_total, line_net_after_items)
    line_out = []
    for i, ln in enumerate(lines):
        disc = item_by_line[i] + order_shares[i]
        line_out.append({"sku": ln["sku"], "category": ln.get("category"), "qty": ln["qty"],
                         "unit_price": ln["unit_price"], "line_total": line_totals[i],
                         "item_discount": item_by_line[i], "order_discount": order_shares[i],
                         "discount": disc, "net": line_totals[i] - disc})
    applied = []
    for r, idxs, s in apps:
        e = {"rule": r.id, "type": r.type, "units": [units[i].uid for i in idxs], "saving": s}
        if r.once_days:
            e["once_days"] = r.once_days
        applied.append(e)
    for r, d in order_apps:
        e = {"rule": r.id, "type": r.type, "scope": "order", "units": [], "saving": d}
        if r.once_days:
            e["once_days"] = r.once_days
        applied.append(e)
    rejected.sort(key=lambda x: (x[0], x[1]["rule"]))
    total_discount = items_saving + order_total
    return {
        "subtotal": subtotal, "item_discount": items_saving, "order_discount": order_total,
        "total_discount": total_discount, "total": subtotal - total_discount, "lines": line_out,
        "trace": {"applied": applied, "rejected": [x[1] for x in rejected], "version": version, "search": stats},
    }
