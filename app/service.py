"""Quote / redeem / confirm orchestration."""
from __future__ import annotations

import uuid

from psycopg.types.json import Jsonb

from . import db, engine
from .registry import registry

ALREADY = "once_per_30_days_already_redeemed"
NEED_CUSTOMER = "customer_required_for_once_per_30_days"


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


def _qid() -> str:
    return "Q-" + uuid.uuid4().hex[:16]


def create_quote(cart: dict) -> tuple[str, dict]:
    version, rs = registry.active()
    blocked: dict[str, str] = {}
    if rs.limited:
        cust = cart.get("customer_id")
        if not cust:
            blocked = {rid: NEED_CUSTOMER for rid in rs.limited}
        else:
            blocked = {rid: ALREADY for rid in db.active_claims(cust, list(rs.limited))}
    result = engine.price_cart(rs, cart, blocked, version)  # pure CPU, no DB
    qid = _qid()
    with db.pool.connection() as conn:
        db.insert_quote(conn, qid, cart.get("customer_id"), version, cart, blocked, result)
    return qid, result


def replay(qid: str) -> dict:
    row = db.get_quote(qid)
    if not row:
        raise NotFound(qid)
    rs = registry.get(row["version"])
    again = engine.price_cart(rs, row["cart"], row["blocked"], row["version"])
    return {"quote_id": qid, "version": row["version"], "match": again == row["result"],
            "stored_total": row["result"]["total"], "replayed_total": again["total"], "quote": again}


def redeem(qid: str) -> dict:
    """Reserve the once-per-N-days claims this quote used. If another order already holds one, reprice WITHOUT
    that offer (new quote, parent = this one) and try again. Idempotent per quote."""
    with db.pool.connection() as conn:
        row = conn.execute("SELECT * FROM quotes WHERE id=%s FOR UPDATE", (qid,)).fetchone()
        if not row:
            raise NotFound(qid)
        if row["redeem_result"] is not None:
            return row["redeem_result"]
        cust, version, cart = row["customer_id"], row["version"], row["cart"]
        rs = registry.get(version)
        blocked, result, cur = dict(row["blocked"]), row["result"], qid
        if cust:  # one lock per customer (not per rule): no lock-ordering deadlocks, other customers unaffected
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("claims:" + cust,))
        while True:
            limited = [(a["rule"], a["once_days"]) for a in result["trace"]["applied"] if a.get("once_days")]
            if limited and not cust:
                raise Conflict("customer_id required to redeem a once-per-customer offer")
            failed = [rid for rid, _ in limited if conn.execute(db.ACTIVE_CLAIM_SQL, (cust, rid)).fetchone()]
            if not failed:
                break
            for rid in failed:
                blocked[rid] = ALREADY
            result = engine.price_cart(rs, cart, blocked, version)
            nxt = _qid()
            db.insert_quote(conn, nxt, cust, version, cart, blocked, result, parent=cur)
            cur = nxt
        for rid, days in limited:
            conn.execute("INSERT INTO offer_claims(customer_id, rule_id, quote_id, window_days, status, reserved_until) "
                         "VALUES (%s,%s,%s,%s,'reserved', now() + make_interval(secs => %s))",
                         (cust, rid, cur, days, db.RESERVE_SECONDS))
        out = {"quote_id": cur, "original_quote_id": qid, "repriced": cur != qid,
               "redeemed_offers": [rid for rid, _ in limited],
               "blocked_offers": sorted(set(blocked) - set(row["blocked"])),
               "reserved_for_seconds": db.RESERVE_SECONDS, "quote": result}
        conn.execute("UPDATE quotes SET redeem_result=%s WHERE id=%s", (Jsonb(out), qid))
        return out


def _final(conn, qid):
    row = conn.execute("SELECT redeem_result FROM quotes WHERE id=%s FOR UPDATE", (qid,)).fetchone()
    if not row:
        raise NotFound(qid)
    if row["redeem_result"] is None:
        raise Conflict("quote has not been redeemed")
    return row["redeem_result"]


def confirm(qid: str) -> dict:
    """Order placed: turn the reservation into a committed claim (starts the 30-day window)."""
    with db.pool.connection() as conn:
        res = _final(conn, qid)
        want = len(res["redeemed_offers"])
        done = conn.execute("SELECT count(*) AS n FROM offer_claims WHERE quote_id=%s AND status='committed'",
                            (res["quote_id"],)).fetchone()["n"]
        upd = conn.execute("UPDATE offer_claims SET status='committed', claimed_at=now() "
                           "WHERE quote_id=%s AND status='reserved' AND reserved_until > now() RETURNING rule_id",
                           (res["quote_id"],)).fetchall()
        if done + len(upd) != want:
            raise Conflict("reservation expired; re-quote and redeem again")  # raising rolls the tx back
        return {"quote_id": res["quote_id"], "committed_offers": res["redeemed_offers"]}


def release(qid: str) -> dict:
    """Order abandoned explicitly: free the claims immediately (otherwise they lapse after the hold)."""
    with db.pool.connection() as conn:
        res = _final(conn, qid)
        n = conn.execute("UPDATE offer_claims SET status='released' WHERE quote_id=%s AND status='reserved'",
                         (res["quote_id"],)).rowcount
        return {"quote_id": res["quote_id"], "released": n}
