"""Rule validation + compilation (pure, no I/O).

A rule set is compiled once per version into an immutable CompiledRuleSet:
  * rules are sorted canonically (priority desc, id asc) -> every tie-break is deterministic
  * an inverted index (sku/category -> rules) means a cart only ever looks at relevant rules
"""
from __future__ import annotations

from dataclasses import dataclass

PER_UNIT = ("percent_off", "fixed_off")
GROUP = ("bxgy", "bundle")
ORDER = ("spend_threshold", "nth_visit")
ALL_TYPES = PER_UNIT + GROUP + ORDER


def _int(v, name, minimum=0):
    if isinstance(v, bool) or not isinstance(v, int) or v < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return v


def _target(t, name):
    if not isinstance(t, dict) or len(t) != 1 or next(iter(t)) not in ("sku", "category"):
        raise ValueError(f'{name} must be {{"sku": ...}} or {{"category": ...}}')
    k, v = next(iter(t.items()))
    if not isinstance(v, str) or not v:
        raise ValueError(f"{name} value must be a non-empty string")
    return (k, v)


def _percent_milli(p, name):
    if isinstance(p, bool) or not isinstance(p, (int, float)) or not (0 < p <= 100):
        raise ValueError(f"{name} must be a number in (0, 100]")
    return round(p * 1000)  # thousandths of a percent -> integer maths only


def _discount(d, name):
    if not isinstance(d, dict) or d.get("type") not in ("percent", "fixed"):
        raise ValueError(f'{name} must be {{"type": "percent"|"fixed", "value": n}}')
    if d["type"] == "percent":
        return ("percent", _percent_milli(d.get("value"), name + ".value"))
    return ("fixed", _int(d.get("value"), name + ".value", 1))


@dataclass(frozen=True, eq=False)
class Rule:
    id: str
    type: str
    priority: int
    group: str | None
    once_days: int | None
    idx: int          # canonical position (0 = most preferred)
    tkeys: tuple      # all (kind, value) targets this rule needs present in the cart
    p: dict           # parsed, type-specific parameters
    raw: dict


def _parse(raw: dict, idx: int) -> Rule:
    if not isinstance(raw, dict):
        raise ValueError("each rule must be an object")
    rid = raw.get("id")
    if not isinstance(rid, str) or not rid:
        raise ValueError("rule.id must be a non-empty string")
    try:
        typ = raw.get("type")
        if typ not in ALL_TYPES:
            raise ValueError(f"type must be one of {ALL_TYPES}")
        prio = _int(raw.get("priority", 0), "priority", -10**6)
        group = raw.get("group")
        if group is not None and (not isinstance(group, str) or not group):
            raise ValueError("group must be a non-empty string")
        once = raw.get("limit_once_per_days")
        if once is not None:
            once = _int(once, "limit_once_per_days", 1)
        if typ == "percent_off":
            t = _target(raw.get("target"), "target")
            p, tk = {"t": t, "pm": _percent_milli(raw.get("percent"), "percent")}, (t,)
        elif typ == "fixed_off":
            t = _target(raw.get("target"), "target")
            p, tk = {"t": t, "amt": _int(raw.get("amount"), "amount", 1)}, (t,)
        elif typ == "bxgy":
            b, g = raw.get("buy") or {}, raw.get("get") or {}
            bt, gt = _target(b.get("target"), "buy.target"), _target(g.get("target"), "get.target")
            p = {"buy": (bt, _int(b.get("qty"), "buy.qty", 1)), "get": (gt, _int(g.get("qty"), "get.qty", 1))}
            tk = (bt,) if bt == gt else (bt, gt)
        elif typ == "bundle":
            items = raw.get("items")
            if not isinstance(items, list) or not items:
                raise ValueError("items must be a non-empty list")
            slots = [(_target(i.get("target"), "items.target"), _int(i.get("qty"), "items.qty", 1)) for i in items]
            p, tk = {"slots": slots, "price": _int(raw.get("price"), "price", 0)}, tuple(dict.fromkeys(s[0] for s in slots))
        elif typ == "spend_threshold":
            p, tk = {"min": _int(raw.get("min_spend"), "min_spend", 0), "disc": _discount(raw.get("discount"), "discount")}, ()
        else:  # nth_visit
            p, tk = {"n": _int(raw.get("n"), "n", 1), "disc": _discount(raw.get("discount"), "discount")}, ()
    except ValueError as e:
        raise ValueError(f"rule {rid!r}: {e}") from None
    return Rule(rid, typ, prio, group, once, idx, tk, p, raw)


class CompiledRuleSet:
    def __init__(self, rules_json: list):
        if not isinstance(rules_json, list):
            raise ValueError("rules must be a list")
        seen = set()
        for r in rules_json:
            rid = r.get("id") if isinstance(r, dict) else None
            if rid in seen:
                raise ValueError(f"duplicate rule id {rid!r}")
            seen.add(rid)
        ordered = sorted(rules_json, key=lambda r: (-(r.get("priority", 0) if isinstance(r.get("priority", 0), int) else 0), str(r.get("id"))))
        self.rules = [_parse(r, i) for i, r in enumerate(ordered)]
        self.by_id = {r.id: r for r in self.rules}
        self.order_rules = [r for r in self.rules if r.type in ORDER]
        self.limited = {r.id: r.once_days for r in self.rules if r.once_days}
        self._index: dict[tuple, list[Rule]] = {}
        for r in self.rules:
            if r.type in ORDER:
                continue
            for k in r.tkeys:
                self._index.setdefault(k, []).append(r)

    def item_candidates(self, present_keys: set) -> list[Rule]:
        """Item-level rules whose every required target exists in the cart (index lookup, no scan of all rules)."""
        found: dict[int, Rule] = {}
        for k in present_keys:
            for r in self._index.get(k, ()):
                found[r.idx] = r
        return [found[i] for i in sorted(found) if all(t in present_keys for t in found[i].tkeys)]
