"""All SQL lives here. Synchronous psycopg3 + connection pool."""
from __future__ import annotations

import os
from pathlib import Path

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

DSN = os.environ.get("DATABASE_URL", "postgresql://app:app@postgres:5432/pricing")
RESERVE_SECONDS = int(os.environ.get("CLAIM_RESERVE_SECONDS", "900"))  # abandoned-order hold: 15 min
pool: ConnectionPool | None = None

ACTIVE_CLAIM_SQL = """
  SELECT 1 FROM offer_claims
   WHERE customer_id = %s AND rule_id = %s
     AND ((status = 'committed' AND claimed_at > now() - make_interval(days => window_days))
       OR (status = 'reserved'  AND reserved_until > now()))
   LIMIT 1"""


def init_pool():
    global pool
    pool = ConnectionPool(DSN, min_size=2, max_size=int(os.environ.get("POOL_MAX", "20")),
                          kwargs={"row_factory": dict_row}, open=False, timeout=15)
    pool.open(wait=True, timeout=60)


def init_schema():
    stmts = [s.strip() for s in (Path(__file__).parent / "schema.sql").read_text().split(";") if s.strip()]
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_lock(727001)")  # two replicas start together: serialise DDL
        try:
            for s in stmts:
                conn.execute(s)
            conn.execute("INSERT INTO ruleset_versions(version, rules, note) VALUES (1, '[]', 'initial empty') "
                         "ON CONFLICT DO NOTHING")
            conn.execute("INSERT INTO active_ruleset(id, version) VALUES (1, 1) ON CONFLICT DO NOTHING")
            conn.commit()
        finally:
            conn.execute("SELECT pg_advisory_unlock(727001)")


def ping() -> bool:
    with pool.connection() as conn:
        return conn.execute("SELECT 1 AS ok").fetchone()["ok"] == 1


# ---- rule sets -------------------------------------------------------------------------------
def publish_ruleset(rules: list, note: str | None) -> int:
    """Insert the new version and flip the active pointer in ONE transaction => atomic for every replica."""
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727002)")
        v = conn.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM ruleset_versions").fetchone()["v"]
        conn.execute("INSERT INTO ruleset_versions(version, rules, note) VALUES (%s,%s,%s)", (v, Jsonb(rules), note))
        conn.execute("UPDATE active_ruleset SET version=%s, updated_at=now() WHERE id=1", (v,))
    return v


def active_version() -> int:
    with pool.connection() as conn:
        return conn.execute("SELECT version FROM active_ruleset WHERE id=1").fetchone()["version"]


def load_rules(version: int):
    with pool.connection() as conn:
        row = conn.execute("SELECT rules FROM ruleset_versions WHERE version=%s", (version,)).fetchone()
    return row["rules"] if row else None


# ---- quotes ----------------------------------------------------------------------------------
def insert_quote(conn, qid, customer_id, version, cart, blocked, result, parent=None):
    conn.execute("INSERT INTO quotes(id, customer_id, version, cart, blocked, result, parent_quote_id) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                 (qid, customer_id, version, Jsonb(cart), Jsonb(blocked), Jsonb(result), parent))


def get_quote(qid):
    with pool.connection() as conn:
        return conn.execute("SELECT * FROM quotes WHERE id=%s", (qid,)).fetchone()


def active_claims(customer_id: str, rule_ids) -> set:
    """Read-only: which of these once-per-N-days rules is currently unavailable to this customer."""
    out = set()
    with pool.connection() as conn:
        for rid in rule_ids:
            if conn.execute(ACTIVE_CLAIM_SQL, (customer_id, rid)).fetchone():
                out.add(rid)
    return out
