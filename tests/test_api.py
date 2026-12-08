"""End-to-end tests against a RUNNING stack (docker compose up).   BASE_URL=http://localhost:8080 python -m unittest tests.test_api -v
Skipped automatically when BASE_URL is not set. Uses only the standard library."""
import concurrent.futures as cf
import json
import os
import unittest
import urllib.error
import urllib.request
import uuid

BASE = os.environ.get("BASE_URL")


def call(method, path, body=None):
    req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


@unittest.skipUnless(BASE, "set BASE_URL to run API tests")
class Api(unittest.TestCase):
    def test_invalid_ruleset_is_rejected_and_not_stored(self):
        before = call("GET", "/rulesets/active")[1]["version"]
        st, _ = call("POST", "/rulesets", {"rules": [{"id": "bad", "type": "percent_off"}]})
        self.assertEqual(st, 422)
        self.assertEqual(call("GET", "/rulesets/active")[1]["version"], before)

    def test_greedy_case_replay_refund(self):
        rules = [{"id": "X", "type": "bxgy", "priority": 10, "buy": {"target": {"sku": "shirt"}, "qty": 2},
                  "get": {"target": {"sku": "cap"}, "qty": 1}},
                 {"id": "Y", "type": "percent_off", "priority": 5, "target": {"sku": "shirt"}, "percent": 40},
                 {"id": "T", "type": "spend_threshold", "min_spend": 99999999, "discount": {"type": "fixed", "value": 1}}]
        st, pub = call("POST", "/rulesets", {"rules": rules, "note": "api test"})
        self.assertEqual(st, 201)
        import time; time.sleep(0.7)
        cart = {"lines": [{"sku": "shirt", "category": "a", "unit_price": 2000, "qty": 2},
                          {"sku": "cap", "category": "b", "unit_price": 1000, "qty": 1}]}
        st, q = call("POST", "/quotes", cart)
        self.assertEqual((st, q["total"]), (201, 3400))
        call("POST", "/rulesets", {"rules": [], "note": "newer version after the quote"})
        time.sleep(0.7)
        st, rp = call("GET", f"/quotes/{q['quote_id']}/replay")
        self.assertTrue(rp["match"])
        self.assertEqual(rp["version"], q["version"])  # replay uses the ORIGINAL version, not the active one
        st, rf = call("GET", f"/quotes/{q['quote_id']}/lines/0/refund")
        self.assertEqual(rf["refund"], q["lines"][0]["net"])

    def test_concurrent_redeem_exactly_one_wins(self):
        call("POST", "/rulesets", {"rules": [{"id": "ONCE", "type": "percent_off", "target": {"sku": "tee"},
                                              "percent": 10, "limit_once_per_days": 30}]})
        import time; time.sleep(0.7)
        c = {"customer_id": "c-" + uuid.uuid4().hex[:6], "lines": [{"sku": "tee", "category": "x", "unit_price": 1000, "qty": 1}]}
        qids = [call("POST", "/quotes", c)[1]["quote_id"] for _ in range(30)]
        with cf.ThreadPoolExecutor(30) as ex:
            res = list(ex.map(lambda q: call("POST", f"/quotes/{q}/redeem")[1], qids))
        self.assertEqual(sum("ONCE" in r["redeemed_offers"] for r in res), 1)


if __name__ == "__main__":
    unittest.main()
