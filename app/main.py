from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import db, service
from .registry import registry
from .rules import CompiledRuleSet

REPLICA = os.environ.get("REPLICA_NAME", "local")
MAX_UNITS = 2000


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_pool()
    db.init_schema()
    registry.start()
    yield
    db.pool.close()


app = FastAPI(title="Promotion & pricing engine", lifespan=lifespan)


@app.middleware("http")
async def add_replica_header(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Replica"] = REPLICA
    return resp


class Line(BaseModel):
    sku: str = Field(min_length=1)
    category: str | None = None
    unit_price: int = Field(ge=0, description="integer minor units")
    qty: int = Field(ge=1, le=1000)


class Cart(BaseModel):
    customer_id: str | None = None
    visit_number: int | None = Field(default=None, ge=1, description="this customer's Nth visit this month")
    lines: list[Line] = Field(min_length=1, max_length=200)


class RuleSetIn(BaseModel):
    rules: list[dict]
    note: str | None = None


@app.get("/health")
def health():
    db.ping()
    return {"status": "ok", "replica": REPLICA, "active_version": registry.active()[0]}


@app.post("/rulesets", status_code=201)
def publish(body: RuleSetIn):
    try:
        CompiledRuleSet(body.rules)  # validate before anything is stored
    except ValueError as e:
        raise HTTPException(422, str(e))
    v = db.publish_ruleset(body.rules, body.note)
    registry.refresh()
    return {"version": v, "rules": len(body.rules)}


@app.get("/rulesets/active")
def active_ruleset():
    v, rs = registry.active()
    return {"version": v, "rules": len(rs.rules)}


@app.post("/quotes", status_code=201)
def quote(cart: Cart):
    if sum(l.qty for l in cart.lines) > MAX_UNITS:
        raise HTTPException(422, f"cart exceeds {MAX_UNITS} units")
    qid, result = service.create_quote(cart.model_dump())
    return {"quote_id": qid, "version": result["trace"]["version"], **result}


@app.get("/quotes/{qid}")
def get_quote(qid: str):
    row = db.get_quote(qid)
    if not row:
        raise HTTPException(404, "quote not found")
    return {"quote_id": qid, "version": row["version"], "customer_id": row["customer_id"],
            "parent_quote_id": row["parent_quote_id"], "cart": row["cart"], **row["result"]}


@app.get("/quotes/{qid}/replay")
def replay(qid: str):
    try:
        return service.replay(qid)
    except service.NotFound:
        raise HTTPException(404, "quote not found")


@app.get("/quotes/{qid}/lines/{n}/refund")
def line_refund(qid: str, n: int):
    """Refund for returning line n in full = what the customer actually paid for it (after its share of every discount)."""
    row = db.get_quote(qid)
    if not row:
        raise HTTPException(404, "quote not found")
    lines = row["result"]["lines"]
    if not 0 <= n < len(lines):
        raise HTTPException(404, "line not found")
    return {"quote_id": qid, "line": n, "refund": lines[n]["net"], "discount_carried": lines[n]["discount"]}


def _wrap(fn, qid):
    try:
        return fn(qid)
    except service.NotFound:
        raise HTTPException(404, "quote not found")
    except service.Conflict as e:
        raise HTTPException(409, str(e))


@app.post("/quotes/{qid}/redeem")
def redeem(qid: str):
    return _wrap(service.redeem, qid)


@app.post("/quotes/{qid}/confirm")
def confirm(qid: str):
    return _wrap(service.confirm, qid)


@app.post("/quotes/{qid}/release")
def release(qid: str):
    return _wrap(service.release, qid)
